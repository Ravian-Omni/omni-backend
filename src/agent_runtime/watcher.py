"""The reply watcher (Settings, Team & Inbox, Watch replies): no task needed.

Every few minutes in working hours it checks each sent campaign thread in Gmail, then tells Brain_Hands of partner referrals
and booked meetings (agent_runtime/inbound.py). Jev reads every new
reply and the user's rules route it: unsubscribe, out of office and not now are recorded at once;
the rest become a handoff with a drafted answer for the contact's owner, who is told on Slack and by
email and sends from the handoff card. Nothing is ever sent to a contact from here.
"""

import asyncio
from collections import Counter
from datetime import datetime, timedelta
from types import SimpleNamespace
from typing import Any

from loguru import logger

from src.agent_runtime import crm, delivery, inbound, inbox, llm, prefs
from src.agent_runtime.tools import artifacts, campaign
from src.configs.datetime_utils import dt
from src.database import chat_collection, chat_owner, list_artifacts_of_kind, update_chat_history, users_with_pref

TICK_SECONDS = 60  # how often it checks whether a sweep is due
PERSON_ROUTES = ("handoff", "propose_meeting", "answer")
EVENT_DAYS = 14  # what becomes of an email (a bounce, a spam mark) is asked for this long after it went out
_states: dict[str, dict[str, Any]] = {}


def state(user_id: str) -> dict[str, Any]:
    """When this user's replies were last checked, what was found, and whether a check is running."""
    return _states.setdefault(user_id, {"last_sweep": None, "summary": None, "running": False})


def due(rules: dict, now: datetime, last: datetime | None) -> bool:
    """Watching is on, it is working time, and the last sweep is old enough."""
    in_hours = rules["work_start"] <= now.hour < rules["work_end"] and (rules["weekends"] or now.weekday() < 5)
    return rules["watch"] and in_hours and (last is None or now - last >= timedelta(minutes=rules["every_minutes"]))


def context(record: dict, user_id: str) -> SimpleNamespace:
    """What the campaign and inbox helpers need, for the chat a send log (or a plan) belongs to."""
    import os

    async def emit(content: dict) -> None:  # a handoff card in that chat, live and after a reload
        collection = await chat_collection(record["chat_id"]) or "omni"
        await update_chat_history(record["chat_id"], {"role": "assistant", "name": "inbox_agent", "raw_message": content,
                                                      "usage": {}, "task_id": record.get("task_id")}, collection)
        try:
            from src.dependencies import get_websocket_manager

            await (await get_websocket_manager()).send_chat_message(
                session_id=record["chat_id"], source="inbox_agent",
                content={"role": "assistant", "name": "inbox_agent", "content": content, "type": content["type"],
                         "call_id": None, "capability_id": None, "task_id": record.get("task_id")})
        except Exception as e:
            logger.debug(f"[watcher] chat {record['chat_id']} not open: {e}")

    # data_sources: artifacts.write reads it; without it every record_reply from a sweep raised AttributeError
    return SimpleNamespace(chat_id=record["chat_id"], user_id=user_id, task_id=record.get("task_id"), persona="inbox_agent",
                           artifacts_dir=os.path.dirname(record["path"]), emit=emit, data_sources=set())


CHECK_IN = "they asked to wait and that time has passed, so write a short, friendly note that picks the conversation up again"


async def _draft(ctx, plan_id: str, route: str, reply: str, read: dict, to: str) -> str:
    """A short suggested answer for the owner to edit ("" when it cannot be written)."""
    if route == "handoff":
        return ""
    try:
        brief = (artifacts.load(ctx, plan_id).get("meta") or {}).get("brief") or {}
        slots = await inbox.free_slots(ctx.user_id) if route == "propose_meeting" else []
    except Exception:
        brief, slots = {}, []
    from src.agent_runtime import results  # it reads this module

    try:
        name = results._name((await results.people_of(ctx.user_id, ctx.chat_id, plan_id)).get(to) or {}) if brief else ""
        return await llm.complete(
            "You draft a short, plain reply to a prospect's email for a salesperson to review and send. "
            "Use only facts from the brief; no new claims, prices or promises. What they ask and the brief does not say, you do not "
            "guess: say you will find out and come back to them. Under 90 words. Plain text, no subject line. "
            "Sign with the sender name from the brief.",
            f"Their name: {name or 'not known'}\nTheir reply:\n{reply}\n\nWhat to do: {CHECK_IN if route == 'check_in' else route.replace('_', ' ')}"
            + (f"; offer these times (say they are suggestions): {', '.join(slots)}" if slots else "")
            + f"\nJev's reading: {read}\nCampaign brief: {brief}",
            max_tokens=400,
        )
    except Exception as e:
        logger.warning(f"[watcher] draft failed: {e}")
        return ""


async def suggest(handoff: dict) -> str:
    """An answer to a reply, written when the user asks for one ("" when it cannot be)."""
    try:
        ctx = context((await artifacts.load_record(handoff["chat_id"], handoff["plan_id"]))[0], handoff["user_id"])
    except FileNotFoundError:  # the campaign is gone: the reply itself is what there is to go by
        ctx = SimpleNamespace(user_id=handoff["user_id"])
    route = handoff["route"] if handoff["route"] in ("check_in", "propose_meeting") else "propose_meeting" if handoff["read"].get("intent") == "interested" else "answer"
    return await _draft(ctx, handoff["plan_id"], route, handoff["reply"], handoff["read"], handoff["contact"])


async def _facts(user_id: str, route: str, read: dict) -> dict:
    """Jev's reading, with the free times meeting_slots finds when the route is propose_meeting: for a caller that writes
    the answer itself."""
    if route != "propose_meeting":
        return read
    try:
        return {**read, "free_times": await inbox.free_slots(user_id)}
    except Exception as e:  # no calendar: the answer is written without times
        logger.warning(f"[watcher] free times failed: {e}")
        return read


async def settle(ctx, plan_id: str, found: dict[str, Any], draft: bool = True) -> list[dict[str, Any]]:
    """Record the bounces and replies campaign.fetch_replies found, which holds those people's follow-ups, and hand the ones a
    person must answer to their owner; returns the handoffs."""
    opened = await campaign.settle_bounces(ctx, plan_id, found["bounces"])
    for r in found["replies"]:
        route, read = r.get("route") or "handoff", r.get("read") or {}  # without Jev's reading, a person decides
        await campaign.record_reply(ctx, plan_id, r["to"], read.get("intent", "other"), route, "", r.get("message_id") or "",
                                    text=r["text"], subject=r.get("subject", ""), thread_id=r["thread_id"], read=read)
        if route in PERSON_ROUTES:
            opened.append(await inbox.open_handoff(ctx, contact=r["to"], route=route, reply=r["text"], plan_id=plan_id,
                                                   read=read if draft else await _facts(ctx.user_id, route, read),
                                                   thread_id=r["thread_id"], subject=r.get("subject", ""),
                                                   draft=await _draft(ctx, plan_id, route, r["text"], read, r["to"]) if draft else ""))
    return [{"id": h["id"], "contact": h["contact"], "owner": h["owner"] or "shared inbox", "notified": h["notified"]} for h in opened]


async def _events(user_id: str, logs: list[tuple[SimpleNamespace, list[dict]]]) -> int:
    """Ask the sending service what became of the emails that went out through it; returns how many bounced or were marked as spam."""
    since = (dt.now() - timedelta(days=EVENT_DAYS)).isoformat()
    waiting = [r["at"] for _, rows in logs for r in rows if r.get("service") == "resend" and r.get("status") == "sent" and str(r.get("at")) > since]
    if not waiting:
        return 0
    events = {e["id"]: e.get("last_event") or "" async for e in delivery.emails(user_id, datetime.fromisoformat(min(waiting)) - timedelta(minutes=5))}
    return sum([await campaign.record_events(ctx, plan_id, events) for ctx, rows in logs for plan_id in {r["plan_id"] for r in rows if r.get("service") == "resend"}])


async def sweep(user_id: str = "local_user", draft: bool = True) -> dict:
    """Check every sent campaign thread of this user's once; returns what happened. draft False (a check Brain_Hands asked for): each
    handoff carries the facts and no drafted answer (draft ""), since the caller writes it."""
    mine = state(user_id)
    if mine["running"]:
        return mine["summary"] or {}
    mine["running"] = True
    rules = await prefs.get(user_id, "inbox")
    summary: dict[str, Any] = {"threads_checked": 0, "replies": 0, "bounces": 0, "routes": Counter(), "handoffs": [], "errors": [],
                               "dry_run": rules["dry_run"], "at": dt.now_iso()}
    try:
        logs = []
        for record in await list_artifacts_of_kind("send_log"):
            if await chat_owner(record["chat_id"]) not in (user_id, None):  # another user's campaign, in another mailbox; None: older data
                continue
            ctx = context(record, user_id)
            try:
                logs.append((ctx, artifacts.load(ctx, record["id"]).get("rows", [])))
            except FileNotFoundError:
                continue
        if not rules["dry_run"]:
            try:
                summary["bounces"] += await _events(user_id, logs)
            except Exception as e:  # the replies are still read
                summary["errors"].append(str(e))
        for ctx, rows in logs:
            for plan_id in {r["plan_id"] for r in rows if r.get("plan_id")}:
                async with campaign.reading[plan_id]:
                    try:
                        found = await campaign.fetch_replies(ctx, plan_id)
                    except RuntimeError as e:  # Gmail not connected: nothing else can be checked either
                        summary["errors"].append(str(e))
                        return summary
                    summary["threads_checked"] += found["threads_checked"]
                    summary["bounces"] += len(found["bounces"])
                    summary["replies"] += len(found["replies"])
                    summary["routes"].update(r.get("route") or "handoff" for r in found["replies"])
                    if not rules["dry_run"]:
                        summary["handoffs"] += await settle(ctx, plan_id, found, draft)
        if not rules["dry_run"]:  # what else Brain_Hands is told: partner referrals and booked meetings (off without BRAIN_HANDS_URL)
            for key, check in (("referrals", lambda: inbound.referrals(user_id, rules["partners"], mine["last_sweep"])),
                               ("meetings", lambda: inbound.meetings(user_id)),
                               ("crm_suppressed", lambda: crm.pull_suppressed(user_id))):  # the CRM's do-not-contact list into ours
                try:
                    summary[key] = await check()
                except Exception as e:  # one failing never stops the other, or the replies already recorded
                    summary["errors"].append(f"{key}: {e}")
        return summary
    finally:
        summary["routes"] = dict(summary["routes"])
        mine.update(last_sweep=datetime.now().astimezone(), summary=summary, running=False)


async def run_forever() -> None:
    """Started with the app; sweeps for each user whenever their Settings say one is due."""
    while True:
        try:
            await inbox.wake()
            for user_id in await users_with_pref("inbox"):  # watching is off until a user saves it on
                if (due(await prefs.get(user_id, "inbox"), datetime.now().astimezone(), state(user_id)["last_sweep"])
                        and await prefs.agent_enabled(user_id, "inbox_agent")):
                    result = await sweep(user_id)
                    logger.info(f"[watcher] {result.get('replies', 0)} new replies, {len(result.get('handoffs', []))} handed off")
        except Exception as e:
            logger.warning(f"[watcher] sweep failed: {e}")
        await asyncio.sleep(TICK_SECONDS)

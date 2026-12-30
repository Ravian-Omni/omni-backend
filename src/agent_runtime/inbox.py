"""Replies a person must answer: who owns them (Settings, Team) and the handoffs waiting for them.

The Inbox Agent opens a handoff when Jev's route needs a person (handoff, propose_meeting, answer);
the owner claims it, edits the drafted reply and sends it from the handoff card.
"""

import os
import uuid
from datetime import date, datetime, timedelta

from loguru import logger

from src.agent_runtime import prefs
from src.configs.datetime_utils import dt
from src.database import chat_collection, due_snoozes, list_suppressed, save_handoff, update_chat_history, update_handoff

WORK_HOURS = (9, 17)  # meeting times are offered on weekdays inside these hours, the user's local time


def owner_for(team: dict, email: str, row_owner: str = "") -> dict | None:
    """The member who answers this contact: the contact's own owner, the owner of their email
    domain, then the default owner. None means the shared inbox (whoever claims it)."""
    members = {m["name"].lower(): m for m in team.get("members", [])}
    domain = email.rsplit("@", 1)[-1].lower()
    for name in (row_owner, (team.get("account_owners") or {}).get(domain, ""), team.get("default_owner", "")):
        if name and name.lower() in members:
            return members[name.lower()]
    return None


def link(handoff: dict) -> str:
    """The chat this reply is answered in, open at its card. On Railway the address is known; else the app runs on this computer."""
    host = os.getenv("RAILWAY_PUBLIC_DOMAIN", "")
    base = os.getenv("DAXAGENT_PUBLIC_URL", "").rstrip("/") or (f"https://{host}" if host else "http://localhost:5123")
    return f"{base}/#/chat/{handoff['chat_id']}?reply={handoff['id']}"


async def post(chat_id: str, content: dict, task_id: str | None = None) -> None:
    """Put a card in a chat outside of a task: there after a reload, and at once when the chat is open."""
    await update_chat_history(chat_id, {"role": "assistant", "name": "inbox_agent", "raw_message": content, "usage": {}, "task_id": task_id},
                              await chat_collection(chat_id) or "omni")
    try:
        from src.dependencies import get_websocket_manager

        await (await get_websocket_manager()).send_chat_message(
            session_id=chat_id, source="inbox_agent",
            content={"role": "assistant", "name": "inbox_agent", "content": content, "type": content["type"],
                     "call_id": None, "capability_id": None, "task_id": task_id})
    except Exception as e:
        logger.debug(f"[inbox] chat {chat_id} not open: {e}")


async def open_handoff(ctx, *, contact: str, route: str, reply: str, read: dict | None = None, plan_id: str = "",
                       thread_id: str = "", subject: str = "", draft: str = "", row_owner: str = "") -> dict:
    """Store the handoff, assign its owner and show it in the chat; returns it with the owner's details."""
    from src.services import brain_hands

    team = await prefs.get(ctx.user_id, "team")
    owner = owner_for(team, contact, row_owner)
    handoff = await save_handoff({
        "id": f"handoff-{uuid.uuid4().hex[:8]}", "user_id": ctx.user_id, "chat_id": ctx.chat_id, "plan_id": plan_id,
        "contact": contact.lower(), "thread_id": thread_id, "owner": owner["name"] if owner else "", "route": route,
        "subject": subject, "reply": reply, "read": read or {}, "draft": draft,
    })
    await ctx.emit({"type": "handoff", "handoff": handoff})
    notified = await notify(ctx.user_id, handoff, owner, team)
    await brain_hands.push_reply(
        handoff["id"], handoff["subject"], handoff["reply"], email=handoff["contact"], thread_id=handoff["thread_id"],
        intent=handoff["read"].get("intent", "other"), route=handoff["route"], draft=handoff["draft"],
        campaign_id=handoff["plan_id"], handoff_id=handoff["id"])
    return {**handoff, "owner_details": owner, "notified": notified}


async def remind(handoff: dict, until: date) -> dict:
    """Put a reply away until a day: wake() brings it back then."""
    return await update_handoff(handoff["id"], route="snooze", status="done", read={**handoff["read"], "snooze_until": until.isoformat()})


async def wake() -> list[dict]:
    """The people who said "not now", or whom the user put off, and whose day has come: each is a reply to answer again
    (route check_in), with its card in the chat, and its owner is told. One who opted out meanwhile stays away."""
    back = []
    for h in await due_snoozes(dt.now().date().isoformat()):
        read, gone = {k: v for k, v in h["read"].items() if k != "snooze_until"}, await list_suppressed(h["user_id"])
        if h["contact"] in gone or h["contact"].rsplit("@", 1)[-1] in gone:
            await update_handoff(h["id"], read=read)
            continue
        back.append(await update_handoff(h["id"], route="check_in", status="open", draft="", read=read))
        await post(h["chat_id"], {"type": "handoff", "handoff": back[-1]})  # one DAX put away by itself never had a card
        team = await prefs.get(h["user_id"], "team")
        await notify(h["user_id"], back[-1], owner_for(team, h["contact"], h["owner"]), team)
    return back


def pick_slots(busy: list[tuple[datetime, datetime]], start: datetime, days: int = 5, minutes: int = 30, limit: int = 3) -> list[datetime]:
    """The first free time on each of the next working days (one per day, so the offer spreads out)."""
    picked, day = [], start.replace(minute=0, second=0, microsecond=0)
    while len(picked) < limit and day < start + timedelta(days=days + 4):
        if day.weekday() < 5:
            t = day.replace(hour=WORK_HOURS[0])
            while t + timedelta(minutes=minutes) <= day.replace(hour=WORK_HOURS[1]):
                end = t + timedelta(minutes=minutes)
                if t >= start + timedelta(hours=2) and not any(b0 < end and t < b1 for b0, b1 in busy):
                    picked.append(t)
                    break
                t += timedelta(minutes=30)
        day = (day + timedelta(days=1)).replace(hour=0)
    return picked


async def free_slots(user_id: str, days: int = 5, minutes: int = 30) -> list[str]:
    """Free meeting times from the user's Google Calendar (raises when Calendar is not connected)."""
    from src.agent_runtime.tools.sales import composio_call

    now = datetime.now().astimezone()
    result = await composio_call(user_id, "googlecalendar", "GOOGLECALENDAR_FIND_FREE_SLOTS", {
        "time_min": now.isoformat(timespec="seconds"), "time_max": (now + timedelta(days=days + 4)).isoformat(timespec="seconds"),
    }, "Google Calendar")
    if not (result or {}).get("successful", True):
        raise RuntimeError(f"Google Calendar: {(result or {}).get('error')}")
    calendars = ((result or {}).get("data") or {}).get("calendars") or {}
    busy = [(datetime.fromisoformat(b["start"]).astimezone(), datetime.fromisoformat(b["end"]).astimezone())
            for cal in calendars.values() for b in cal.get("busy", [])]
    return [t.isoformat(timespec="minutes") for t in pick_slots(busy, now, days, minutes)]


async def upcoming(user_id: str, start: datetime, end: datetime) -> list[dict]:
    """The user's Google Calendar events between start and end: id, status, title, start, end, attendees (email and name),
    description and link. Raises RuntimeError when Calendar is not connected or answers with an error."""
    from src.agent_runtime.tools.sales import composio_call

    result = await composio_call(user_id, "googlecalendar", "GOOGLECALENDAR_EVENTS_LIST", {
        "calendarId": "primary", "timeMin": start.isoformat(timespec="seconds"), "timeMax": end.isoformat(timespec="seconds"),
        "singleEvents": True, "orderBy": "startTime", "maxResults": 50,
    }, "Google Calendar")
    if not (result or {}).get("successful", True):
        raise RuntimeError(f"Google Calendar: {(result or {}).get('error')}")
    data = (result or {}).get("data") or {}
    items = data.get("items") or (data.get("response_data") or {}).get("items") or []
    when_of = lambda t: (t or {}).get("dateTime") or (t or {}).get("date") or ""  # noqa: E731
    return [{"id": e.get("id") or "", "status": e.get("status") or "", "summary": e.get("summary") or "",
             "start": when_of(e.get("start")), "end": when_of(e.get("end")),
             "attendees": [{"email": a["email"], "name": a.get("displayName") or ""} for a in e.get("attendees") or [] if a.get("email")],
             "description": str(e.get("description") or "")[:1500], "link": e.get("htmlLink") or ""} for e in items]


async def events_with(user_id: str, email: str, when: str = "") -> list[dict]:
    """The user's Google Calendar events that `email` is invited to: within a day of `when`, else over the next 14 days."""
    now = datetime.now().astimezone()
    try:
        at = datetime.fromisoformat(when).astimezone() if when else None
    except ValueError:
        at = None
    start, end = (at - timedelta(days=1), at + timedelta(days=1)) if at else (now - timedelta(days=1), now + timedelta(days=14))
    return [{**e, "attendees": [a["email"] for a in e["attendees"]]} for e in await upcoming(user_id, start, end)
            if any(a["email"].lower() == email.lower() for a in e["attendees"])]


async def notify(user_id: str, handoff: dict, owner: dict | None, team: dict) -> list[str]:
    """Tell the owner (or the shared inbox) about a handoff on Slack and by email; returns what was sent or why not."""
    from src.agent_runtime.tools.sales import composio_call, gmail_call

    who = owner["name"] if owner else "the shared inbox"
    again = handoff["route"] == "check_in"
    text = ((f"It is time to write to {handoff['contact']} again. They said:\n" if again else f"Reply from {handoff['contact']} needs you ({handoff['route'].replace('_', ' ')}).\n")
            + f"> {handoff['reply'][:400]}\n"
            + f"{'Write to them' if again else 'Read it and answer'} here: {link(handoff)}" + ("" if owner else "\nWhoever takes it, claim it there."))
    slack_to = (owner or {}).get("slack") or ("" if owner else team.get("slack_channel", ""))
    emails = [owner["email"]] if owner and owner.get("email") else ([] if owner else [m["email"] for m in team.get("members", []) if m.get("email")])
    done = []
    if team.get("notify_slack", True) and slack_to:
        try:
            await composio_call(user_id, "slack", "SLACK_SEND_MESSAGE", {"channel": slack_to, "markdown_text": text}, "Slack")
            done.append(f"Slack {slack_to}")
        except Exception as e:
            done.append(f"Slack not sent: {e}")
    if team.get("notify_email", True):
        for email in emails:
            try:
                await gmail_call(user_id, "GMAIL_SEND_EMAIL", {"recipient_email": email, "subject": f"Reply from {handoff['contact']} for {who}",
                                                               "body": text, "user_id": "me", "is_html": False})
                done.append(f"email {email}")
            except Exception as e:
                done.append(f"email to {email} not sent: {e}")
    return done

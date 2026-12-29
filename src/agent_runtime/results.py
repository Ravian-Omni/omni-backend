"""What came of the user's campaigns: each one person by person (campaign page, Results), all of them in a list (Campaigns),
and every reply (Replies).

Nothing is stored here: it is read from the send logs, the clicks on tracked links, the replies (handoffs) and the schedule's own
plan of what goes out next. A mailbox cannot tell what became of an email, so delivered and opened are known only for the ones
that went through a sending service.
"""

from collections import defaultdict
from typing import Any

from src.agent_runtime import creatives, leads, schedule, watcher
from src.agent_runtime.delivery import RANK
from src.agent_runtime.tools import artifacts, campaign
from src.database import clicks_of, find_artifacts, list_conversations, list_handoffs, list_schedules

FAR = ("delivered", "opened", "clicked")  # how far an email got, each including the ones after it


async def people_of(user_id: str, chat_id: str, plan_id: str) -> dict[str, dict[str, Any]]:
    """A campaign's contacts by address ({} when it or its list is gone)."""
    try:
        record, plan = await artifacts.load_record(chat_id, plan_id)
        found, _ = await artifacts.find(watcher.context(record, user_id), (plan.get("meta") or {}).get("audience_artifact_id") or "")
    except FileNotFoundError:
        return {}
    return {leads.email_of(r): r for r in found["rows"] if leads.email_of(r)}


def _name(row: dict[str, Any]) -> str:
    return leads._named(row) or creatives.field(row, "first_name")


def _far(steps: Any) -> int:
    """How far the best of these emails got (RANK); one that came back says nothing of the others."""
    return max((r for s in steps if (r := RANK.get(s["event"], 0)) < RANK["bounced"]), default=0)


def _state(p: dict[str, Any]) -> str:
    """The one word for where a person stands."""
    if p["bounced"] or p["reply"]:
        return "bounced" if p["bounced"] else "unsubscribed" if p["reply"]["intent"] == "unsubscribe" else "replied"
    if p["steps"]:
        if p["why"] == "suppressed":
            return "unsubscribed"
        got = _far(p["steps"].values())
        return next((name for name in reversed(FAR) if RANK[name] <= got), "sent")
    return "left_out" if p["why"] else "waiting"


async def of_campaign(user_id: str, chat_id: str, plan_id: str) -> dict[str, Any]:
    """Everyone on the campaign's list: what they got, how far it got, what they answered and what comes next; with the totals,
    over the campaign and per step. Raises FileNotFoundError when the plan or its contact list is gone."""
    row, settings = await schedule.current(user_id, plan_id)
    if row and row["settings"]["service"] == "resend":
        await schedule.refresh(user_id, chat_id, plan_id)
    c = await schedule.load(user_id, chat_id, plan_id, settings)
    running = bool(row and row["status"] == "active")
    clicks, log = await clicks_of(plan_id), await campaign.log_rows(c.ctx, plan_id)
    replies = {h["contact"]: h for h in reversed(await list_handoffs(user_id, None, chat_id))  # the latest of each person counts
               if h["plan_id"] == plan_id and h["route"] not in ("bounce", "auto_reply")}

    def person(to: str, contact: dict[str, Any], why: str) -> dict[str, Any]:
        return {"to": to, "name": _name(contact), **{k: creatives.field(contact, k) for k in ("company", "title", "phone")}, "why": why,
                "steps": {}, "reply": None, "bounced": "", "away": False, "next": None, "problems": []}

    people = {to or f"no address {i}": person(to, contact, why) for i, (to, contact, why) in enumerate(c.listed)}
    for r in log:
        to, status = str(r["to"]).lower(), r.get("status")
        if to not in people:
            if r.get("plan_id") != plan_id:  # an unsubscribe from another campaign
                continue
            people[to] = person(to, {}, "no longer on the list")
        p = people[to]
        if status == "sent":
            n, clicked = int(r.get("step") or 1), clicks.get((to, int(r.get("step") or 1)))
            event = "clicked" if clicked and RANK.get(r.get("event") or "", 0) < RANK["clicked"] else r.get("event") or ""
            p["steps"].setdefault(n, {"at": r.get("at"), "event": event, "service": r.get("service") or "gmail", "subject": r.get("subject") or "", "clicked_at": clicked[1] if clicked else None})
        elif status == "replied":
            h = replies.get(to)
            p["reply"] = {"at": r.get("at"), "intent": r.get("intent") or "other", "until": (h or {}).get("read", {}).get("snooze_until") or "",
                          "id": h["id"] if h else None, "open": bool(h and h["status"] in ("open", "claimed")),
                          "after": max((n for n, s in p["steps"].items() if str(s["at"]) <= str(r.get("at"))), default=None)}
        elif status == "bounced":
            p["bounced"] = r.get("at") or "yes"
        elif status == "auto_reply":
            p["away"] = True
        elif status in ("skipped", "blocked") and r.get("reason"):
            p["problems"].append({"step": r.get("step"), "at": r.get("at"), "why": r["reason"]})
    if running:
        for x in (await schedule.planned(user_id, c))[0]:
            p = people[x.person.to]
            p["next"] = p["next"] or {"step": x.step.n, "at": x.at, "channel": x.step.m["channel"]}
    for p in people.values():
        p["state"] = _state(p)

    def total(rows: list[dict[str, Any]], steps_of) -> dict[str, int]:
        far = [_far(steps_of(p)) for p in rows]
        return {"written": len(rows), **{name: sum(RANK[name] <= n for n in far) for name in FAR}}

    written = [p for p in people.values() if p["steps"]]
    steps = []
    for n in sorted(c.steps):
        got = [p for p in written if n in p["steps"]]
        steps.append({**{k: c.steps[n][k] for k in ("step", "channel", "role", "day")}, **total(got, lambda p, n=n: [p["steps"][n]]),
                      "replied": sum(p["state"] == "replied" and p["reply"]["after"] == n for p in got)})
    states = defaultdict(int)
    for p in people.values():
        if p["state"] not in FAR:  # those are totals already, each with the people who got further in it
            states[p["state"]] += 1
    order = {to: i for i, to in enumerate(people)}
    latest = lambda p: max([str(s["at"]) for s in p["steps"].values()] + [str((p["reply"] or {}).get("at") or ""), str(p["bounced"])], default="")  # noqa: E731
    shown = sorted(people.items(), key=lambda kv: (latest(kv[1]), -order[kv[0]]), reverse=True)
    return {"status": row["status"] if row else None, "service": settings.service, "totals": {"people": len(people), **total(written, lambda p: p["steps"].values()), **states},
            "tracked": any(s["service"] == "resend" for p in written for s in p["steps"].values()), "steps": steps, "people": [p for _, p in shown]}


async def campaigns(user_id: str) -> list[dict[str, Any]]:
    """Every campaign of the user's with where it stands, the one with the latest news first."""
    records = {r["id"]: r for r in reversed(await find_artifacts(user_id, "", "", 20_000))}
    schedules = {s["plan_id"]: s for s in await list_schedules(user_id=user_id)}
    chats = {c["chat_id"]: c["title"] or "" for c in await list_conversations(user_id)}
    waiting: dict[str, int] = defaultdict(int)
    for h in await list_handoffs(user_id, "active"):
        waiting[h["plan_id"]] += h["route"] != "bounce"
    log: dict[str, dict[str, set]] = defaultdict(lambda: defaultdict(set))
    last: dict[str, str] = {}
    for r in (r for rec in records.values() if rec["kind"] == "send_log" for r in leads._rows(rec["path"])):
        if (plan_id := r.get("plan_id")) and r.get("status") in ("sent", "replied", "bounced") and r.get("intent") != "unsubscribe":
            log[plan_id][r["status"]].add(str(r.get("to") or "").lower())
            last[plan_id] = max(last.get(plan_id, ""), str(r.get("at") or ""))
    out = []
    for rec in (r for r in records.values() if r["kind"] == "campaign_plan"):
        try:
            _, plan = await artifacts.load_record(rec["chat_id"], rec["id"])
        except FileNotFoundError:
            continue
        s, audience = schedules.get(rec["id"]), records.get((plan.get("meta") or {}).get("audience_artifact_id") or "")
        rows, got = plan.get("rows") or [], log[rec["id"]]
        out.append({"id": rec["id"], "chat_id": rec["chat_id"], "title": rec["title"], "from": chats.get(rec["chat_id"], ""), "created_at": rec["created_at"],
                    "steps": len({(x.get("step") or 1) for x in rows}), "messages": len(rows), "approved": sum(x.get("status") == "approved" for x in rows),
                    "people": audience["row_count"] if audience else None, "status": s["status"] if s else "by_hand" if got["sent"] else "draft", "note": s["note"] if s else "",
                    **{name: len(got[name]) for name in ("sent", "replied", "bounced")}, "to_answer": waiting[rec["id"]],
                    "last": max(rec["created_at"] or "", last.get(rec["id"], ""), s["approved_at"] if s else "")})
    return sorted(out, key=lambda c: c["last"], reverse=True)


async def replies(user_id: str) -> list[dict[str, Any]]:
    """Every reply, the latest first, with the person's name and company and the campaign's title."""
    found, plans, out = await list_handoffs(user_id), {}, []
    titles = {r["id"]: r["title"] for r in await find_artifacts(user_id, "", "campaign_plan", 5000)}
    for h in found:
        if h["plan_id"] not in plans:
            plans[h["plan_id"]] = await people_of(user_id, h["chat_id"], h["plan_id"])
        contact = plans[h["plan_id"]].get(h["read"].get("address") or h["contact"]) or {}
        out.append({**h, "name": _name(contact), **{k: creatives.field(contact, k) for k in ("company", "title", "phone")}, "campaign": titles.get(h["plan_id"], "")})
    return out

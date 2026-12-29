"""Replies in the user's HubSpot: each one is a note on the person's contact record (Settings, Team & Inbox; off until switched on).

Someone HubSpot does not know is added only when a person has to answer them, never for an unsubscribe or an out-of-office.
It runs in the background and never holds up a reply; what went wrong last is shown on the campaign page, Replies.
"""

import asyncio
from html import escape
from typing import Any
from urllib.parse import quote

from loguru import logger

from src.agent_runtime import creatives, delivery, prefs
from src.configs.datetime_utils import dt
from src.database import load_pref, mark_pushed, save_pref, was_pushed

NOTE_TO_CONTACT = 202  # HubSpot's own number for this kind of link
SETTLED = ("suppress", "snooze", "auto_reply")
_tasks: set[asyncio.Task] = set()


async def log_reply(ctx: Any, plan_id: str, to: str, intent: str, route: str, subject: str, text: str, message_id: str) -> None:
    if (await prefs.get(ctx.user_id, "inbox"))["hubspot"]:
        task = asyncio.create_task(_note(ctx, plan_id, to, intent, route, subject, text, message_id))
        _tasks.add(task)
        task.add_done_callback(_tasks.discard)


async def last_error(user_id: str) -> str:
    """Why the last reply could not be logged, or ""."""
    return await load_pref(user_id, "hubspot_error") or ""


async def _ask(user_id: str, method: str, path: str, body: dict | None = None, query: dict[str, str] | None = None, missing_ok: bool = False) -> dict | None:
    status, data = await delivery.call(user_id, "hubspot", method, f"/crm/v3/objects/{path}", body, query=query)
    if status == 404 and missing_ok:
        return None
    if status >= 300:
        raise RuntimeError(delivery._why(status, data))
    return data


async def _note(ctx: Any, plan_id: str, to: str, intent: str, route: str, subject: str, text: str, message_id: str) -> None:
    if await was_pushed(key := f"hubspot:{message_id}"):
        return
    try:
        contact = await _ask(ctx.user_id, "GET", f"contacts/{quote(to, safe='')}", query={"idProperty": "email"}, missing_ok=True)
        if not contact:
            if route in SETTLED:
                return
            from src.agent_runtime.results import people_of

            row = (await people_of(ctx.user_id, ctx.chat_id, plan_id)).get(to) or {}
            known = {"firstname": "first_name", "lastname": "last_name", "company": "company", "jobtitle": "title", "phone": "phone"}
            contact = await _ask(ctx.user_id, "POST", "contacts", {"properties": {"email": to, **{k: v for k, f in known.items() if (v := creatives.field(row, f))}}})
        lines = [f"Replied to a campaign ({intent.replace('_', ' ')})", *([f"Subject: {subject}"] if subject else []), "", *text[:20000].splitlines()]
        await _ask(ctx.user_id, "POST", "notes", {
            "properties": {"hs_timestamp": dt.now().strftime("%Y-%m-%dT%H:%M:%SZ"), "hs_note_body": "<br>".join(escape(line) for line in lines)},
            "associations": [{"to": {"id": contact["id"]}, "types": [{"associationCategory": "HUBSPOT_DEFINED", "associationTypeId": NOTE_TO_CONTACT}]}]})
        await mark_pushed(key)
        await save_pref(ctx.user_id, "hubspot_error", "")
    except Exception as e:  # the reply itself is safe: this is only its copy
        logger.warning(f"[hubspot] a reply was not logged: {e}")
        await save_pref(ctx.user_id, "hubspot_error", str(e)[:300])

"""Replies handed to a person by the Inbox Agent: list them, claim or reassign them, edit and send the answer; and every
other reply, which DAX settled itself (the campaign page, Replies).

Send is the owner's own click, so it is the approval: the answer goes out as a reply in the contact's
Gmail thread (or a new email when there is no thread), exactly as the owner left it.
"""

from collections import Counter
from datetime import date
from typing import Literal

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from src.database import get_handoff, list_handoffs, list_suppressed, update_handoff

router = APIRouter()


async def _own(handoff_id: str, user_id: str) -> dict:
    """The handoff, only for its own user. user_id "": a caller on this computer that does not say (a hosted app always does, auth.as_user)."""
    h = await get_handoff(handoff_id)
    if not h or (user_id and h["user_id"] != user_id):
        raise HTTPException(status_code=404, detail="No such handoff")
    return h


class HandoffUpdate(BaseModel):
    owner: str | None = Field(None, max_length=80)
    draft: str | None = Field(None, max_length=10000)
    status: Literal["open", "claimed", "done"] | None = None
    snooze_until: date | None = Field(None, description="Put it away until this day, when it comes back as one to answer")


class HandoffSend(BaseModel):
    body: str = Field(..., min_length=1, max_length=10000)


class ReplyText(BaseModel):
    text: str = Field(..., min_length=1, max_length=4000)


@router.get("")
async def handoffs(status: str | None = "active", chat_id: str | None = None, user_id: str = "local_user") -> dict:
    """Newest first; status "active" (default) = open or claimed, "" = all."""
    return {"handoffs": await list_handoffs(user_id, status or None, chat_id)}


@router.get("/replies")
async def replies(chat_id: str, plan_id: str, user_id: str = "local_user") -> dict:
    """Every reply to a campaign, the latest first, with who wrote."""
    from src.agent_runtime import hubspot, results, watcher

    return {"replies": await results.replies(user_id, chat_id, plan_id), "last_check": watcher.state(user_id)["last_sweep"], "hubspot_error": await hubspot.last_error(user_id)}


@router.get("/waiting")
async def waiting(user_id: str = "local_user") -> dict:
    """How many replies wait for an answer in each chat (the number on the chat in the sidebar)."""
    return {"chats": Counter(h["chat_id"] for h in await list_handoffs(user_id, "active") if h["route"] != "bounce")}


@router.post("/jev/read")
async def jev_read(body: ReplyText, user_id: str = "local_user") -> dict:
    """Jev's reading of a pasted reply and the route the user's rules give it (Settings, Try a reply)."""
    from src.agent_runtime import jev, prefs

    try:
        read = await jev.read_reply(body.text)
    except jev.JevError as e:
        raise HTTPException(status_code=400, detail=str(e))
    route = jev.route(read, await prefs.get(user_id, "inbox"))
    return {"read": read, "route": route, "meaning": jev.ROUTES[route]}


@router.get("/watch/status")
async def watch_status(user_id: str = "local_user") -> dict:
    """When the reply watcher last ran and what it found."""
    from src.agent_runtime import watcher

    s = watcher.state(user_id)
    return {"last_sweep": s["last_sweep"].isoformat() if s["last_sweep"] else None, "running": s["running"], "summary": s["summary"]}


@router.post("/watch/sweep")
async def sweep_now(user_id: str = "local_user") -> dict:
    """Check every campaign thread now (the Check now button), whatever the schedule says."""
    from src.agent_runtime import watcher

    return await watcher.sweep(user_id)


@router.get("/{handoff_id}")
async def one_handoff(handoff_id: str, user_id: str = "") -> dict:
    return await _own(handoff_id, user_id)


@router.patch("/{handoff_id}")
async def change_handoff(handoff_id: str, body: HandoffUpdate, user_id: str = "") -> dict:
    from src.agent_runtime import inbox

    h = await _own(handoff_id, user_id)
    if body.snooze_until:
        return await inbox.remind(h, body.snooze_until)
    # a reply put away and opened again is one to write to anew
    route = {"route": "check_in"} if body.status == "open" and h["route"] == "snooze" else {}
    return await update_handoff(handoff_id, **body.model_dump(exclude={"snooze_until"}), **route)


@router.post("/{handoff_id}/draft")
async def draft_answer(handoff_id: str, user_id: str = "") -> dict:
    """Write an answer for the user to edit; nothing is sent."""
    from src.agent_runtime import watcher

    h = await _own(handoff_id, user_id)
    if not (text := await watcher.suggest(h)):
        raise HTTPException(status_code=502, detail="Could not write a draft just now. Try again, or write the answer yourself.")
    return await update_handoff(handoff_id, draft=text)


@router.post("/{handoff_id}/send")
async def send_handoff(handoff_id: str, body: HandoffSend, user_id: str = "") -> dict:
    from src.agent_runtime.tools.sales import gmail_call

    h = await _own(handoff_id, user_id)
    if h["status"] == "sent":
        raise HTTPException(status_code=409, detail="Already sent")
    if h["route"] == "bounce":  # its contact is the mailer-daemon; the address it names takes no mail
        raise HTTPException(status_code=409, detail="A bounce has no one to answer: mark it done")
    if h["route"] == "check_in" and {h["contact"], h["contact"].rsplit("@", 1)[-1]} & await list_suppressed(h["user_id"]):  # it is us who write first here
        raise HTTPException(status_code=409, detail="They asked not to be written to since")
    if h["thread_id"]:
        slug, args = "GMAIL_REPLY_TO_THREAD", {"thread_id": h["thread_id"], "recipient_email": h["contact"], "message_body": body.body}
    else:
        subject = h["subject"] if h["subject"].lower().startswith("re:") else f"Re: {h['subject']}".strip()
        slug, args = "GMAIL_SEND_EMAIL", {"recipient_email": h["contact"], "subject": subject, "body": body.body}
    try:
        result = await gmail_call(h["user_id"], slug, {**args, "user_id": "me", "is_html": False})
    except RuntimeError as e:
        raise HTTPException(status_code=400, detail=str(e))
    if not (result or {}).get("successful", True):
        raise HTTPException(status_code=502, detail=f"Gmail did not send it: {(result or {}).get('error')}")
    return await update_handoff(handoff_id, draft=body.body, status="sent")

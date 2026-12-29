"""The redirect behind a tracked link (/r/<token>): it records the click, tells Brain_Hands and sends the reader on.

Open to anyone (a recipient has no session), so it only ever redirects to an address stored when the email was sent."""

from html import escape

from fastapi import APIRouter, HTTPException
from fastapi.responses import HTMLResponse, RedirectResponse

from src.configs.datetime_utils import dt
from src.database import get_link, record_click, suppress_email
from src.services import brain_hands

router = APIRouter()
unsubscribe = APIRouter()  # /u/<token>, behind the Unsubscribe button of an email sent through a sending service (delivery.py)
PAGE = ('<!doctype html><meta name="viewport" content="width=device-width"><title>Unsubscribe</title>'
        '<body style="font-family:Arial,sans-serif;max-width:420px;margin:15vh auto;padding:0 20px;color:#1F2328">')


@router.get("/{token}")
async def follow(token: str):
    link = await get_link(token)
    if not link or not link["url"].startswith("http"):
        raise HTTPException(status_code=404, detail="Unknown link")
    click_id = await record_click(token)
    brain_hands.push_in_background("click", f"click:{token}:{click_id}", link["subject"], f"{link['recipient']} clicked {link['url']}",
                                   email=link["recipient"], url=link["url"], campaign_id=link["plan_id"], step=link["step"], clicked_at=dt.now_iso())
    return RedirectResponse(link["url"], status_code=302)


async def _reader(token: str) -> tuple[str, str]:
    """(the user who wrote, the reader's address) of an unsubscribe link."""
    link = await get_link(token)
    if not link or not link["url"].startswith("unsubscribe:"):
        raise HTTPException(status_code=404, detail="Unknown link")
    return link["url"].removeprefix("unsubscribe:"), link["recipient"]


@unsubscribe.get("/{token}")
async def ask(token: str):
    """Only asks: mail scanners open every link, and that must not unsubscribe anyone."""
    _, reader = await _reader(token)
    return HTMLResponse(f'{PAGE}<p>Stop all emails to <b>{escape(reader)}</b>?</p><form method="post"><button style="padding:10px 18px;border:0;'
                        'border-radius:6px;background:#1F2328;color:#fff;font-size:15px">Unsubscribe</button></form>')


@unsubscribe.post("/{token}")
async def stop(token: str):
    """The mail app's own button posts here, and so does the page above."""
    from src.agent_runtime import crm

    user_id, reader = await _reader(token)
    await suppress_email(user_id, reader, "unsubscribe")
    crm.later(lambda: crm.suppress(reader, "unsubscribe"))
    return HTMLResponse(f"{PAGE}<p>Done. You will get no more emails from us at <b>{escape(reader)}</b>.</p>")

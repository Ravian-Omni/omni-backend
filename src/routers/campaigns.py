"""Campaign Console endpoints: preview, merged export and copy assist for campaign_plan artifacts."""

import csv
import io
from collections import Counter
from typing import Any

import os

from typing import Literal

from fastapi import APIRouter, File, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, Response
from pydantic import BaseModel, Field

from src.agent_runtime import assets, clicks, creatives, delivery, designs, postcards, prefs, results, schedule
from src.agent_runtime.tools.artifacts import load_record
from src.configs.datetime_utils import dt
from src.database import chat_owner, delete_creative, get_creative, list_creatives, update_creative

router = APIRouter()


async def _plan_and_audience(chat_id: str, plan_id: str) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    try:
        _, plan = await load_record(chat_id, plan_id)
        audience_id = (plan.get("meta") or {}).get("audience_artifact_id")
        if not audience_id:
            raise HTTPException(status_code=400, detail="This campaign plan names no audience (meta.audience_artifact_id)")
        _, audience = await load_record(chat_id, audience_id)
    except FileNotFoundError as e:
        raise HTTPException(status_code=404, detail=str(e))
    return plan, audience.get("rows", [])


class CreativeLink(BaseModel):
    url: str = Field("", max_length=2000, description="A public link to the creative ('' to clear)")


@router.post("/{chat_id}/{plan_id}/creatives")
async def upload_creatives(chat_id: str, plan_id: str, files: list[UploadFile] = File(...)) -> dict:
    """Ad creatives for a campaign: images, PDFs or text, up to 10 MB each; each is read once for the copywriter."""
    try:
        record, _ = await load_record(chat_id, plan_id)
    except FileNotFoundError as e:
        raise HTTPException(status_code=404, detail=str(e))
    saved = []
    for f in files:
        mime = assets.kind_of(f.filename or "", f.content_type or "")
        if not mime:
            raise HTTPException(status_code=415, detail=f"{f.filename}: use an image (PNG, JPEG, GIF, WebP), a PDF or a text file")
        data = await f.read()
        if len(data) > assets.MAX_BYTES:
            raise HTTPException(status_code=413, detail=f"{f.filename} is over 10 MB")
        saved.append(await assets.store(chat_id, plan_id, os.path.dirname(record["path"]), f.filename or "file", mime, data))
    return {"creatives": saved}


@router.get("/{chat_id}/{plan_id}/creatives")
async def campaign_creatives(chat_id: str, plan_id: str) -> dict:
    return {"creatives": await list_creatives(chat_id, plan_id)}


@router.get("/creatives/{creative_id}/file")
async def creative_file(creative_id: str):
    c = await get_creative(creative_id)
    if not c or not os.path.exists(c["path"]):
        raise HTTPException(status_code=404, detail="No such creative")
    return FileResponse(c["path"], media_type=c["mime"], filename=c["name"])


@router.patch("/creatives/{creative_id}")
async def set_creative_link(creative_id: str, body: CreativeLink) -> dict:
    url = body.url.strip()
    if url and not url.startswith(("https://", "http://")):
        raise HTTPException(status_code=422, detail="Use a full link starting with https://")
    c = await update_creative(creative_id, url)
    if not c:
        raise HTTPException(status_code=404, detail="No such creative")
    return c


@router.delete("/creatives/{creative_id}")
async def remove_creative(creative_id: str) -> dict:
    c = await get_creative(creative_id)
    if not c:
        raise HTTPException(status_code=404, detail="No such creative")
    await delete_creative(creative_id)
    if os.path.exists(c["path"]):
        os.remove(c["path"])
    return {"deleted": creative_id}


@router.get("/{chat_id}/{plan_id}/preview")
async def preview(chat_id: str, plan_id: str, request: Request, recipient: int = 0, user_id: str = "local_user"):
    """Every step as one recipient will get it (`html`: as their mail app shows it), plus issue counts across the whole audience."""
    plan, audience = await _plan_and_audience(chat_id, plan_id)
    brief = (plan.get("meta") or {}).get("brief") or {}
    files = {c["id"]: c for c in await list_creatives(chat_id, plan_id)}
    saved = await prefs.get(user_id, "email_designs")
    counts = Counter(
        issue for row in audience for step in creatives.steps_for(plan, row)
        for issue in creatives.message(step, row, brief, files, saved)["issues"]
    )
    row = audience[recipient] if 0 <= recipient < len(audience) else {}
    messages = [creatives.message(step, row, brief, files, saved) for step in creatives.steps_for(plan, row)]
    for m in messages:
        if m["channel"] == "email":
            body, is_html = designs.shown(m, saved, row, brief, clicks.base() or str(request.base_url), files)
            m["html"] = body if is_html else designs.typed(body)
        elif m["channel"] == "direct_mail":
            m["sides"] = postcards.sides(m, saved["brand"], brief, files, clicks.base() or str(request.base_url))
    return {
        "recipients": len(audience),
        "index": recipient,
        "recipient": {k: creatives.field(row, k) for k in ("full_name", "company", "title", "email", "phone", "city", "state")},
        "messages": messages,
        "issues": dict(counts),
        "held": creatives.blocking(list(counts)),  # the ones that keep an email from going out; the rest is advice
    }


class TestEmail(BaseModel):
    step: int
    recipient: int = Field(0, ge=0)
    to: str = Field("", max_length=200)


@router.post("/{chat_id}/{plan_id}/test")
async def send_test(chat_id: str, plan_id: str, body: TestEmail, user_id: str = "local_user") -> dict:
    """One step, exactly as one recipient would get it, sent to the user or a team member instead."""
    from src.agent_runtime.tools.sales import composio_upload
    from src.routers.email_templates import deliver_test

    plan, audience = await _plan_and_audience(chat_id, plan_id)
    if body.recipient >= len(audience):
        raise HTTPException(status_code=404, detail="No such recipient")
    row, brief = audience[body.recipient], (plan.get("meta") or {}).get("brief") or {}
    step = next((s for s in creatives.steps_for(plan, row) if int(s.get("step") or 1) == body.step and s.get("channel", "email") == "email"), None)
    if not step:
        raise HTTPException(status_code=404, detail="This step does not go to this recipient")
    files = {c["id"]: c for c in await list_creatives(chat_id, plan_id)}
    saved = await prefs.get(user_id, "email_designs")
    m = creatives.message(step, row, brief, files, saved)
    html, is_html = designs.shown(m, saved, row, brief, clicks.base(), files)
    try:
        attached = [delivery.file(files[a]["path"], files[a]["name"]) if is_html and delivery.EMBEDDED.search(html)
                    else await composio_upload(files[a]["path"], "GMAIL_SEND_EMAIL", "gmail") for a in m["attachments"] if a in files]
    except RuntimeError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return {"sent_to": await deliver_test(user_id, body.to, m["subject"], html, is_html, attached), "issues": creatives.blocking(m["issues"])}


@router.get("/{chat_id}/{plan_id}/export")
async def export(chat_id: str, plan_id: str):
    """One CSV row per recipient x step, fully rendered: a mail-merge file and a call sheet."""
    plan, audience = await _plan_and_audience(chat_id, plan_id)
    brief = (plan.get("meta") or {}).get("brief") or {}
    approved_only = any(s.get("status") == "approved" for s in plan.get("rows", []))
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(["recipient", "name", "company", "email", "phone", "step", "role", "channel", "subject", "body", "issues"])
    for i, row in enumerate(audience, 1):
        for step in creatives.steps_for(plan, row):
            if approved_only and step.get("status") != "approved":
                continue
            m = creatives.message(step, row, brief)
            writer.writerow([i, creatives.field(row, "full_name"), creatives.field(row, "company"), m["to"], m["phone"],
                             m["step"], m["role"], m["channel"], m["subject"], m["body"], "; ".join(m["issues"])])
    return Response("\ufeff" + buf.getvalue(), media_type="text/csv; charset=utf-8",
                    headers={"Content-Disposition": f'attachment; filename="{plan_id}-merged.csv"'})


# ---- The schedule (agent_runtime/schedule.py) ----


async def _plan_of(user_id: str, chat_id: str, plan_id: str) -> None:
    """Only the plan's owner sees or starts its schedule: it sends from their accounts, and the daily limit is counted over their chats."""
    if await chat_owner(chat_id) != user_id:
        raise HTTPException(status_code=404, detail="No such campaign")
    if (row := await schedule.get_schedule(plan_id)) and (row["user_id"], row["chat_id"]) != (user_id, chat_id):
        raise HTTPException(status_code=404, detail="No such campaign")


async def _shown(user_id: str, chat_id: str, plan_id: str) -> dict:
    row, settings = await schedule.current(user_id, plan_id)
    if row and row["settings"]["service"] == "resend":
        await schedule.refresh(user_id, chat_id, plan_id)
    try:
        forecast = await schedule.forecast(user_id, chat_id, plan_id, settings, running=bool(row and row["status"] in ("active", "done")))
    except FileNotFoundError as e:
        raise HTTPException(status_code=404, detail=str(e))
    state = {k: row[k] for k in ("status", "note", "approved_at", "wait_until")} if row else None
    return {"schedule": state and {**state, "changed": row["digest"] != forecast["digest"]}, "settings": settings, "forecast": forecast}


@router.get("/{chat_id}/{plan_id}/schedule")
async def get_schedule(chat_id: str, plan_id: str, user_id: str = "local_user") -> dict:
    """The campaign's schedule (null before the first approval), its settings and what happens next."""
    await _plan_of(user_id, chat_id, plan_id)
    return await _shown(user_id, chat_id, plan_id)


@router.post("/{chat_id}/{plan_id}/forecast")
async def forecast_schedule(chat_id: str, plan_id: str, settings: schedule.Settings, user_id: str = "local_user") -> dict:
    """What the campaign would do with these settings; nothing is saved."""
    await _plan_of(user_id, chat_id, plan_id)
    try:
        return await schedule.forecast(user_id, chat_id, plan_id, settings)
    except FileNotFoundError as e:
        raise HTTPException(status_code=404, detail=str(e))


class Approval(BaseModel):
    settings: schedule.Settings
    digest: str = Field(description="From the forecast the user approved: the messages must still be those")


@router.post("/{chat_id}/{plan_id}/schedule")
async def approve_schedule(chat_id: str, plan_id: str, body: Approval, user_id: str = "local_user") -> dict:
    """The user approves the whole sequence and starts it."""
    await _plan_of(user_id, chat_id, plan_id)
    try:
        await schedule.approve(user_id, chat_id, plan_id, body.settings, body.digest)
    except FileNotFoundError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=409, detail=str(e))
    return await _shown(user_id, chat_id, plan_id)


@router.post("/{chat_id}/{plan_id}/schedule/{action}")
async def change_schedule(chat_id: str, plan_id: str, action: Literal["pause", "resume", "stop", "clear-bounces"], user_id: str = "local_user") -> dict:
    """Pause, resume or stop it; clear-bounces: the user checked the list, and first emails may go out again."""
    await _plan_of(user_id, chat_id, plan_id)
    if action == "clear-bounces":
        await prefs.put(user_id, "sending", {**await prefs.get(user_id, "sending"), "bounces_cleared_at": dt.now_iso()})
    else:
        try:
            await schedule.act(user_id, plan_id, action)
        except ValueError as e:
            raise HTTPException(status_code=409, detail=str(e))
    return await _shown(user_id, chat_id, plan_id)


@router.get("/{chat_id}/{plan_id}/standing")
async def standing(chat_id: str, plan_id: str, user_id: str = "local_user") -> dict:
    """Where the campaign stands, for its card in the chat."""
    await _plan_of(user_id, chat_id, plan_id)
    try:
        return await results.standing(user_id, chat_id, plan_id)
    except FileNotFoundError as e:
        raise HTTPException(status_code=404, detail=str(e))


@router.get("/{chat_id}/{plan_id}/results")
async def campaign_results(chat_id: str, plan_id: str, user_id: str = "local_user") -> dict:
    """What became of the campaign, person by person."""
    await _plan_of(user_id, chat_id, plan_id)
    try:
        return await results.of_campaign(user_id, chat_id, plan_id)
    except FileNotFoundError as e:
        raise HTTPException(status_code=404, detail=str(e))


class Assist(BaseModel):
    text: str
    instruction: str
    brief: dict[str, Any] | None = None


@router.post("/assist")
async def assist(body: Assist):
    """Rewrite one piece of copy (shorten, change tone, subject lines); nothing is saved."""
    from src.agent_runtime.llm import complete

    system = (
        "You edit cold outbound sales copy. Follow the instruction exactly. Keep every {{token}} unchanged. "
        "Plain text only: no preamble, no quotes, no markdown. Do not invent claims, numbers or customers."
    )
    brief = f"\nBrief: {body.brief}" if body.brief else ""
    return {"text": await complete(system, f"Instruction: {body.instruction}{brief}\n\nCopy:\n{body.text}")}

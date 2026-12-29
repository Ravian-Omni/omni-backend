"""Settings, Email templates: preview a design as it is edited, send the user a test of it, and keep its images.

The designs themselves are the pref "email_designs" (GET and PUT /agents/prefs/email_designs)."""

import os
import re

from fastapi import APIRouter, File, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field

from src.agent_runtime import clicks, creatives, designs, sender

router = APIRouter()
public = APIRouter()  # /e/<name>: recipients' mail apps load the images, so no sign-in

SAMPLE = {"first_name": "Sam", "last_name": "Lee", "full_name": "Sam Lee", "title": "Operations Manager", "company": "Northwind Bakery", "city": "Austin",
          "state": "TX", "industry": "Bakeries", "employees": "24", "email": "sam@example.com"}


class Draft(BaseModel):
    """A template and brand as they are on the screen, saved or not, with sample copy to put in it."""

    template: designs.Template
    brand: designs.Brand
    subject: str = Field("", max_length=300)
    body: str = Field("", max_length=10_000)
    to: str = Field("", max_length=200)


def _email(d: Draft, base: str) -> dict:
    saved = {"brand": d.brand.model_dump(), "templates": [d.template.model_dump()]}
    brief = {"sender_name": "Your name", "sender_title": "Your title", "sender_company": d.brand.company or "Your company",
             "postal_address": "Your postal address", "opt_out": "Reply \"stop\" and I won't email you again."}
    step = {"step": 2, "channel": "email", "subject": d.subject, "body": d.body, "template_id": d.template.id}
    m = creatives.message(step, SAMPLE, brief, {}, saved)
    body, _ = designs.shown(m, saved, SAMPLE, brief, base, {})
    return {"subject": m["subject"], "html": body, "issues": [i.removeprefix("design: ") for i in creatives.blocking(m["issues"])]}


@router.post("/preview")
async def preview(body: Draft, request: Request) -> dict:
    return _email(body, clicks.base() or str(request.base_url))


@router.get("/test-addresses")
async def test_addresses(user_id: str = "local_user") -> dict:
    return {"addresses": await sender.test_addresses(user_id)}


@router.post("/test")
async def send_test(body: Draft, user_id: str = "local_user") -> dict:
    """The template with its sample copy, sent to the user or a team member."""
    email = _email(body, clicks.base())
    return {"sent_to": await deliver_test(user_id, body.to, email["subject"], email["html"], True), "issues": email["issues"]}


async def deliver_test(user_id: str, to: str, subject: str, body: str, is_html: bool, attachments: list[dict] | None = None) -> str:
    try:
        return await sender.send_test(user_id, to, subject, body, is_html, attachments)
    except ValueError as e:
        raise HTTPException(status_code=422, detail=str(e))
    except RuntimeError as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.post("/images")
async def upload_image(file: UploadFile = File(...)) -> dict:
    """A logo or a picture for the templates; its address is open to anyone who has it, as recipients must load it."""
    data = await file.read(10 * 1024 * 1024 + 1)
    if len(data) > 10 * 1024 * 1024:
        raise HTTPException(status_code=413, detail="The image is over 10 MB")
    try:
        return {"url": designs.save_image(data)}
    except ValueError as e:
        raise HTTPException(status_code=415, detail=str(e))


@public.get("/{name}")
async def image(name: str):
    path = os.path.join(designs.images_dir(), name)
    if not re.fullmatch(r"[A-Za-z0-9_-]+\.(png|jpg|gif)", name) or not os.path.exists(path):
        raise HTTPException(status_code=404, detail="No such image")
    return FileResponse(path, headers={"Cache-Control": "public, max-age=31536000, immutable"})

"""The services a campaign goes out through, each the user's own account, connected in Settings, Connections (Composio keeps
the sign-in, and passes each service's own API through).

- gmail: the user's mailbox. The only one for people who have not agreed to hear from the user: sending services ban cold email.
  Composio's own Gmail actions cannot put a picture inside an email, so one that carries its images is built here (gmail()).
- resend: a sending service, for customers and people who opted in. It says what became of every email (delivered, bounced,
  opened, marked as spam), which a mailbox cannot.
- lob: prints and posts a postcard (postcards.py).

Every send carries a key of its own (one plan, step and person), so asking resend or lob twice sends once. find() answers,
after a crash, whether a message did go out.
"""

import base64
import mimetypes
import os
import re
import secrets
import time
from datetime import datetime, timedelta
from email.message import EmailMessage
from email.policy import SMTP
from email.utils import formataddr
from typing import Any

from src.agent_runtime import clicks
from src.database import save_link

NAMES = {"gmail": "Gmail", "resend": "Resend", "lob": "Lob"}
API = {"gmail": "https://gmail.googleapis.com/gmail/v1/users/me", "resend": "https://api.resend.com", "lob": "https://api.lob.com/v1", "hubspot": "https://api.hubapi.com"}
# How far an email got, as resend words it; a later word never takes an earlier one's place
RANK = {"sent": 1, "delivery_delayed": 1, "delivered": 2, "opened": 3, "clicked": 4, "failed": 9, "bounced": 9, "suppressed": 9, "complained": 9}
EMBEDDED = re.compile(r'src="cid:([A-Za-z0-9_-]+\.(?:png|jpg|gif))"')
_accounts: dict[str, tuple[float, dict[str, str]]] = {}


async def accounts(user_id: str) -> dict[str, str]:
    """The user's connected services and the account id of each; raises RuntimeError when Composio is not set up."""
    import asyncio

    from composio import Composio

    from src.configs.llm_configs_manager import LLMConfigManager

    if (hit := _accounts.get(user_id)) and time.monotonic() - hit[0] < 30:
        return hit[1]
    key = LLMConfigManager.get_config("composio_api_key").get("config_list", [{}])[0].get("api_key")
    if not key:
        raise RuntimeError("Composio API key not set. Add it in Settings.")
    found = await asyncio.to_thread(Composio(api_key=key).connected_accounts.list, user_ids=[user_id], statuses=["ACTIVE"], limit=100)
    out = {c.toolkit.slug.lower(): c.id for c in found.items if c.toolkit}
    _accounts[user_id] = (time.monotonic(), out)
    return out


async def call(user_id: str, service: str, method: str, path: str, body: dict | None = None, key: str = "", query: dict[str, str] | None = None) -> tuple[int, dict]:
    """One request to a service's own API: (HTTP status, answer). Raises RuntimeError when the service is not connected; any
    other exception means the outcome is unknown."""
    import asyncio

    from composio import Composio
    from composio_client import APIStatusError

    from src.configs.llm_configs_manager import LLMConfigManager

    account = (await accounts(user_id)).get(service)
    if not account:
        raise RuntimeError(f"{ {**NAMES, 'hubspot': 'HubSpot'}[service]} is not connected. Connect it in Settings, Connections.")
    client = Composio(api_key=LLMConfigManager.get_config("composio_api_key")["config_list"][0]["api_key"])
    extra = [{"name": k, "value": v, "type": "query"} for k, v in (query or {}).items()] + ([{"name": "Idempotency-Key", "value": key, "type": "header"}] if key else [])
    try:
        answer = await asyncio.to_thread(client.tools.proxy, endpoint=f"{API[service]}{path}", method=method, body=body, connected_account_id=account, parameters=extra)
    except APIStatusError as e:
        if e.status_code >= 500:
            raise  # the request may or may not have reached the service
        return e.status_code, e.body if isinstance(e.body, dict) else {"message": str(e)}
    return int(answer.status), answer.data if isinstance(answer.data, dict) else {"message": str(answer.data)}


def _why(status: int, data: dict) -> str:
    error = data.get("error")
    return str((error.get("message") if isinstance(error, dict) else error) or data.get("message") or f"HTTP {status}")[:300]


def embedded(body: str) -> list[dict[str, str]]:
    """The uploaded images an email carries inside itself (designs.render, while DAXAGENT has no public address to load them
    from), as resend takes them."""
    from src.agent_runtime import designs

    names = dict.fromkeys(EMBEDDED.findall(body))
    try:
        return [{**file(os.path.join(designs.images_dir(), name), f"image{i}.{name.rsplit('.', 1)[-1]}"), "content_id": name} for i, name in enumerate(names, 1)]
    except FileNotFoundError as e:
        raise RuntimeError("An uploaded image of this email is gone. Upload it again in Settings, Email templates.") from e


async def gmail(user_id: str, slug: str, arguments: dict[str, Any]) -> Any:
    """Send, reply or draft through the user's Gmail. An email that carries its images is built here and handed to Gmail's own
    API; every other goes through Composio's action. With images, an attachment is what file() gives, not composio_upload."""
    from src.agent_runtime.tools.sales import gmail_call

    body = arguments.get("message_body") or arguments.get("body") or ""
    images = embedded(body) if arguments.get("is_html") else []
    if not images:
        return await gmail_call(user_id, slug, arguments)

    mail, subject, thread = EmailMessage(policy=SMTP), arguments.get("subject") or "", arguments.get("thread_id")
    if thread:  # a reply stays in its conversation, in the reader's mail app too, by these headers
        status, data = await call(user_id, "gmail", "GET", f"/threads/{thread}", query={"format": "metadata"})
        if status >= 300 or not data.get("messages"):
            return {"successful": False, "error": f"Gmail: {_why(status, data)}"}
        heads = [{h["name"].lower(): h["value"] for h in (m.get("payload") or {}).get("headers") or []} for m in data["messages"]]
        subject = re.sub(r"^(?!re:)", "Re: ", heads[0].get("subject", ""), flags=re.I)
        if ids := [h["message-id"] for h in heads if h.get("message-id")]:
            mail["In-Reply-To"], mail["References"] = ids[-1], " ".join(ids)
    mail["To"], mail["Subject"] = arguments["recipient_email"], " ".join(subject.split())
    for name, value in (("From", arguments.get("from_email")), ("Cc", ", ".join(arguments.get("cc") or [])), ("Bcc", ", ".join(arguments.get("bcc") or []))):
        if value:
            mail[name] = value
    mail.set_content(body, subtype="html")
    for i in images:
        kind = i["filename"].rsplit(".", 1)[-1]
        mail.add_related(base64.b64decode(i["content"]), "image", "jpeg" if kind == "jpg" else kind, cid=f"<{i['content_id']}>", filename=i["filename"], disposition="inline")
    for a in arguments.get("attachment") or []:
        main, _, sub = (mimetypes.guess_type(a["filename"])[0] or "application/octet-stream").partition("/")
        mail.add_attachment(base64.b64decode(a["content"]), main, sub, filename=a["filename"])
    message = {"raw": base64.urlsafe_b64encode(mail.as_bytes()).decode(), **({"threadId": thread} if thread else {})}
    draft = slug == "GMAIL_CREATE_EMAIL_DRAFT"
    status, data = await call(user_id, "gmail", "POST", "/drafts" if draft else "/messages/send", {"message": message} if draft else message)
    if status >= 300 or not data.get("id"):
        return {"successful": False, "error": f"Gmail: {_why(status, data)}"}
    return {"successful": True, "data": {**(data.get("message") or {}), "draft_id": data["id"]} if draft else data}


async def unsubscribe_headers(user_id: str, to: str, plan_id: str, step: int | None, subject: str, reply_to: str) -> dict[str, str]:
    """The headers mail apps show as an Unsubscribe button. One press works when DAXAGENT has a public address; else the
    button writes to the reply address, which the reply watcher reads."""
    ways = [f"<mailto:{reply_to}?subject=unsubscribe>"] if reply_to else []
    if not clicks.base():
        return {"List-Unsubscribe": ways[0]} if ways else {}
    token = secrets.token_urlsafe(12)
    await save_link({"token": token, "url": f"unsubscribe:{user_id}", "recipient": to.lower(), "plan_id": plan_id, "step": step, "subject": subject})
    return {"List-Unsubscribe": ", ".join([f"<{clicks.base()}/u/{token}>", *ways]), "List-Unsubscribe-Post": "List-Unsubscribe=One-Click"}


async def send_email(user_id: str, arguments: dict[str, Any], args: dict[str, Any], via: dict[str, Any]) -> dict[str, Any]:
    """An email the send tool made for Gmail, sent through resend instead; the answer has the shape of Gmail's, with
    `refused` when asking again would not help. via: {from_name, from, reply_to, key}."""
    subject = args["subject"]
    body = {"from": formataddr((via.get("from_name") or "", via["from"])), "to": [args["to"]], "subject": subject,
            "html" if arguments.get("is_html") else "text": arguments["body"],
            "headers": await unsubscribe_headers(user_id, args["to"], args.get("plan_id") or "", args.get("step"), subject, via.get("reply_to") or "")}
    if via.get("reply_to"):
        body["reply_to"] = via["reply_to"]
    if attached := [*(arguments.get("attachment") or []), *(embedded(arguments["body"]) if arguments.get("is_html") else [])]:
        body["attachments"] = attached
    status, data = await call(user_id, "resend", "POST", "/emails", body, key=via["key"])
    if status == 409 and data.get("name") == "invalid_idempotent_request":  # sent already: its links and tokens were other ones
        sent = await find(user_id, {"service": "resend", "recipient": args["to"], "subject": subject, "claimed_at": (datetime.now().astimezone() - timedelta(hours=24)).isoformat()})
        return {"successful": bool(sent), "error": "" if sent else "Resend has this email already but does not list it", "data": {"id": (sent or {}).get("mail_id")}}
    if status < 300 and data.get("id"):
        return {"successful": True, "data": {"id": data["id"]}}
    return {"successful": False, "error": f"Resend: {_why(status, data)}", "refused": 400 <= status < 500 and status not in (408, 409, 429)}


def file(path: str, name: str) -> dict[str, str]:
    """An attachment as resend takes it."""
    with open(path, "rb") as f:
        return {"filename": name, "content": base64.b64encode(f.read()).decode()}


async def send_postcard(user_id: str, to: dict[str, str], front: str, back: str, key: str, description: str) -> dict[str, Any]:
    """Order one printed card. `refused`: this address or this card cannot be posted, asking again would not help."""
    status, data = await call(user_id, "lob", "POST", "/postcards", {
        "description": description[:255], "to": to, "front": front, "back": back, "size": "4x6", "use_type": "marketing", "metadata": {"dax": key}}, key=key)
    if status < 300 and data.get("id"):
        return {"successful": True, "data": {"id": data["id"], "expected": data.get("expected_delivery_date"), "preview": data.get("url")}}
    return {"successful": False, "error": f"Lob: {_why(status, data)}", "refused": status == 422, "account": status in (401, 402, 403)}


def _when(value: Any) -> datetime:
    found = datetime.fromisoformat(str(value))
    return found if found.tzinfo else found.astimezone()


async def emails(user_id: str, since: datetime, pages: int = 50):
    """The emails resend sent since then, newest first."""
    query = {"limit": "100"}
    for _ in range(pages):
        status, data = await call(user_id, "resend", "GET", "/emails", query=query)
        if status >= 300:
            raise RuntimeError(f"Resend: {_why(status, data)}")
        for e in data.get("data") or []:
            if _when(e["created_at"]) < since:
                return
            yield e
        if not data.get("has_more") or not data.get("data"):
            return
        query = {"limit": "100", "after": data["data"][-1]["id"]}


async def event(user_id: str, mail_id: str) -> str:
    """What became of one email sent through resend."""
    status, data = await call(user_id, "resend", "GET", f"/emails/{mail_id}")
    if status >= 300:
        raise RuntimeError(f"Resend: {_why(status, data)}")
    return str(data.get("last_event") or "")


async def find(user_id: str, claim: dict[str, Any]) -> dict[str, Any] | None:
    """Whether a message handed to a service before a crash did go out: {mail_id, thread_id}, or None. Raises when it cannot be told."""
    since, to = _when(claim["claimed_at"]) - timedelta(minutes=1), claim["recipient"].lower()
    if claim["service"] == "resend":
        async for e in emails(user_id, since):
            if to in [str(a).lower() for a in e.get("to") or []] and e.get("subject") == claim["subject"]:
                return {"mail_id": e["id"]}
        return None
    if claim["service"] == "lob":
        status, data = await call(user_id, "lob", "GET", "/postcards", query={"metadata[dax]": send_key(claim), "limit": "1"})
        if status >= 300:
            raise RuntimeError(f"Lob: {_why(status, data)}")
        return {"mail_id": data["data"][0]["id"]} if data.get("data") else None
    from src.agent_runtime.tools.sales import gmail_call

    found = await gmail_call(user_id, "GMAIL_FETCH_EMAILS", {"query": f"in:sent to:{to} after:{int(since.timestamp())}", "max_results": 5, "user_id": "me"})
    if not (found or {}).get("successful", True):
        raise RuntimeError(f"Gmail: {(found or {}).get('error')}")
    messages = ((found or {}).get("data") or {}).get("messages") or []
    return {"mail_id": messages[0].get("messageId"), "thread_id": messages[0].get("threadId")} if messages else None


def send_key(claim: dict[str, Any]) -> str:
    return f"dax/{claim['plan_id']}/{claim['step']}/{claim['recipient'].lower()}"[:256]


async def domains(user_id: str) -> list[str] | None:
    """The domains resend may send from for the user; None when the sign-in may not list them (a key that only sends)."""
    status, data = await call(user_id, "resend", "GET", "/domains")
    if status >= 300:
        return None
    return [d["name"].lower() for d in data.get("data") or [] if d.get("status") in ("verified", "partially_verified")]


"""Email templates: what the design adds to an email, what holds it back, that the send tool applies it whatever the agent
passed, and that a test goes only to the user."""

import asyncio
import base64
import json
from email import message_from_bytes
from email.policy import default
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from PIL import Image

from src import auth
from src.agent_runtime import clicks, creatives, delivery, designs, prefs, sender
from src.agent_runtime.tools import sales
from src.database import get_link, save_artifact
from src.routers import email_templates
from tests.unit.test_leads import temp_db  # noqa: F401 - the temp_db fixture

BASE = "https://dax.example.com"
BRIEF = {"sender_name": "Lee Park", "sender_company": "Mine", "postal_address": "1 Main St", "opt_out": "Reply stop to opt out."}
ROW = {"first_name": "Ana", "last_name": "Diaz", "company": "Acme <b>", "email": "ana@acme.com", "email_status": "verified"}
BLOCKS = [{"type": "logo"}, {"type": "heading", "text": "For {{company}}"}, {"type": "content"}, {"type": "button", "text": "Visit", "url": "https://cal.example.net/x"}]
COPY = "Hi {{first_name}},\n\n- One\n- Two\n\n[Book a call](https://mine.com/a?x=1&y=2)\n\nSee **this** at https://mine.com/b."


@pytest.fixture(autouse=True)
def logo(tmp_path, monkeypatch):
    """The brand's uploaded logo, in a data folder of the test's own."""
    monkeypatch.setattr(designs.settings, "ROOT_DIR", str(tmp_path))
    (tmp_path / "email_images").mkdir()
    (tmp_path / "email_images" / "logo.png").write_bytes(b"x")


def saved(**template):
    return designs.Designs(brand={"company": "Mine", "logo": "/e/logo.png", "website": "https://www.mine.com", "primary": "#112233"},
                           templates=[{"id": "t1", "name": "Branded", "blocks": BLOCKS, **template}]).model_dump()


def email(s, body=COPY, row=ROW, brief=BRIEF):
    m = creatives.message({"step": 2, "subject": "Hi", "body": body, "template_id": "t1"}, row, brief, {}, s)
    return m, designs.shown(m, s, row, brief, BASE, {})[0]


@pytest.mark.parametrize("style", ["branded", "personal"])
def test_the_design_wraps_the_copy_and_escapes_what_a_contact_holds(style, monkeypatch):
    monkeypatch.setenv("DAXAGENT_PUBLIC_URL", BASE)
    m, out = email(saved(style=style))
    assert m["design"] == "Branded" and not creatives.blocking(m["issues"])
    assert "Hi Ana," in out and "For Acme &lt;b&gt;" in out and "Acme <b>" not in out
    assert f'src="{BASE}/e/logo.png"' in out and "<li>One</li><li>Two</li>" in out and "<b>this</b>" in out
    assert 'href="https://mine.com/a?x=1&amp;y=2"' in out and "[Book" not in out
    assert out.count("Reply stop to opt out.") == 1 and out.index("Lee Park") < out.index("Visit") < out.index("1 Main St")  # the legal lines come last


def test_your_own_html_gets_the_copy_and_the_opt_out_line_even_without_a_place_for_it():
    s = saved(style="html", html="<html><body><h1>{{company}}</h1>{{content}}</body></html>")
    m, out = email(s, body="Hi {{first_name}}, literally {{ content }}")
    assert "<h1>Acme &lt;b&gt;</h1>" in out and out.index("Reply stop") < out.index("</body>")
    placed = email(saved(style="html", html="<p>{{footer}}</p>{{content}}"))[1]
    assert placed.index("Reply stop") < placed.index("Hi Ana")


@pytest.mark.parametrize("template, why", [
    ({"style": "html", "html": "<p>No slot</p>"}, "no place for the email's text"),
    ({"style": "html", "html": "{{content}}<script>x</script>"}, "script"),
    ({"style": "html", "html": "{{content}}" + "x" * 110_000}, "Gmail cuts"),
    ({"blocks": [{"type": "content"}, {"type": "button", "text": "Go"}]}, "a button needs"),
    ({"blocks": [{"type": "content"}, {"type": "text", "text": "In {{city}}"}]}, "empty city"),
    ({"blocks": [{"type": "content"}, {"type": "logo"}]}, "uploaded image is gone"),
])
def test_what_is_wrong_with_a_design_holds_the_email_back(template, why, tmp_path):
    (tmp_path / "email_images" / "logo.png").unlink()
    assert why in "; ".join(creatives.blocking(email(saved(**template))[0]["issues"]))


def test_copy_with_no_design_reads_as_plain_words():
    m = creatives.message({"step": 2, "subject": "Hi", "body": COPY}, ROW, BRIEF, {}, saved())
    assert "Book a call: https://mine.com/a?x=1&y=2" in m["body"] and "See this at https://mine.com/b." in m["body"]


def test_in_a_designed_email_only_where_a_link_goes_is_tracked(temp_db, monkeypatch):  # noqa: F811
    monkeypatch.setenv("DAXAGENT_PUBLIC_URL", BASE)
    page = ('<style>@import url(https://fonts.example.com/a);</style><link href="https://fonts.example.com/b">'
            '<a class="x" href="https://mine.com/a?x=1&amp;y=2">https://mine.com/a</a> or https://mine.com/c.')
    out = asyncio.run(clicks.rewrite(page, True, "ana@acme.com", "p", 1, "Hi"))
    assert "url(https://fonts.example.com/a)" in out and '<link href="https://fonts.example.com/b">' in out and ">https://mine.com/a</a>" in out
    first, second = (part.split('"')[0].rstrip(".") for part in out.split(f"{BASE}/r/")[1:])
    assert asyncio.run(get_link(first))["url"] == "https://mine.com/a?x=1&y=2"  # the address itself, not its HTML spelling
    assert asyncio.run(get_link(second))["url"] == "https://mine.com/c"


@pytest.fixture
def send(temp_db, tmp_path, monkeypatch):  # noqa: F811
    """The send tool on a plan whose step 1 uses template t1, and a Gmail that records what goes out."""
    monkeypatch.setenv("DAXAGENT_PUBLIC_URL", BASE)
    gmail = AsyncMock(return_value={"successful": True, "data": {}})
    monkeypatch.setattr(sales, "gmail_call", gmail)
    monkeypatch.setattr(sender, "mailbox", AsyncMock(return_value="me@sender.com"))
    plan = {"rows": [{"segment": "all", "step": 1, "channel": "email", "status": "approved", "subject": "Hi", "body": COPY, "template_id": "t1"}],
            "meta": {"audience_artifact_id": "enriched_contacts-a1", "brief": BRIEF}}
    for id_, kind, payload in (("campaign_plan-p1", "campaign_plan", plan), ("enriched_contacts-a1", "enriched_contacts", {"rows": [ROW]})):
        path = tmp_path / f"{id_}.json"
        path.write_text(json.dumps(payload))
        asyncio.run(save_artifact({"id": id_, "chat_id": "chat-1", "task_id": None, "persona": "p", "kind": kind, "title": id_, "path": str(path),
                                   "row_count": 1, "source": "", "created_at": "2026-12-29T00:00:00"}))
    ctx = SimpleNamespace(chat_id="chat-1", user_id="u", persona="outreach", task_id=None, artifacts_dir=str(tmp_path), data_sources=set(),
                          emit=AsyncMock(), decisions=None, send_allowance={"*": 99}, send_approved=set())
    handler = next(t for t in sales.build(ctx) if t.name == "gmail_send_email").handler
    m = creatives.message(plan["rows"][0], ROW, BRIEF)
    run = lambda: asyncio.run(handler({"to": "ana@acme.com", "subject": "Hi", "body": m["body"], "plan_id": "campaign_plan-p1", "step": 1}))  # noqa: E731
    return run, gmail


def test_the_send_tool_puts_the_step_in_its_design_though_the_agent_passed_only_text(send):
    run, gmail = send
    asyncio.run(prefs.put("u", "email_designs", saved()))
    result = run()
    assert not result.get("is_error"), result
    args = gmail.call_args.args[2]
    assert args["is_html"] and "<table" in args["body"] and "Reply stop to opt out." in args["body"]
    assert "https://mine.com/a" not in args["body"] and "https://cal.example.net" not in args["body"]  # every link is tracked


@pytest.mark.parametrize("template, why", [
    (None, "deleted in Settings"),
    ({"blocks": [{"type": "content"}, {"type": "text", "text": "Signed, [Your Name]"}]}, "[Your Name]"),
    ({"blocks": [{"type": "content"}, {"type": "text", "text": "Buy gift cards and send the codes"}]}, "asks for money"),
])
def test_a_design_that_is_gone_or_unfinished_is_not_sent(send, template, why):
    run, gmail = send
    asyncio.run(prefs.put("u", "email_designs", saved(**template) if template else {}))
    result = run()
    assert result.get("is_error") and why in result["content"][0]["text"]
    gmail.assert_not_called()


@pytest.fixture
def client(temp_db):  # noqa: F811
    app = FastAPI()
    app.include_router(email_templates.router, prefix="/email-templates")
    app.include_router(email_templates.public, prefix="/e")
    with TestClient(app) as c:
        yield c


def test_a_test_email_goes_to_the_user_their_team_or_their_company_and_no_one_else(client, monkeypatch):
    monkeypatch.setenv("DAXAGENT_PUBLIC_URL", BASE)
    gmail = AsyncMock(return_value={"successful": True})
    monkeypatch.setattr(sales, "gmail_call", gmail)
    monkeypatch.setattr(sender, "mailbox", AsyncMock(return_value="me@mine.com"))
    asyncio.run(prefs.put("local_user", "team", {"members": [{"name": "Kim", "email": "Kim@Other.com"}]}))
    s = saved()
    draft = {"template": s["templates"][0], "brand": s["brand"], "subject": "Hi {{first_name}}", "body": "Hello"}
    sent = [client.post("/email-templates/test", json={**draft, "to": to}).json().get("sent_to") for to in ("", "kim@other.com", "boss@mine.com")]
    assert sent == ["me@mine.com", "kim@other.com", "boss@mine.com"] and gmail.call_args.args[2]["subject"] == "[Test] Hi Sam"
    assert client.post("/email-templates/test", json={**draft, "to": "ana@acme.com"}).status_code == 422 and gmail.call_count == 3
    monkeypatch.setattr(sender, "mailbox", AsyncMock(return_value="me@gmail.com"))
    assert client.post("/email-templates/test", json={**draft, "to": "stranger@gmail.com"}).status_code == 422  # a free-mail domain is no company


def test_an_uploaded_image_is_kept_as_what_mail_apps_show_and_opens_without_a_session(client):
    data = BytesIO()
    Image.new("RGB", (4, 4)).save(data, "WEBP")
    url = client.post("/email-templates/images", files={"file": ("logo.webp", data.getvalue(), "image/webp")}).json()["url"]
    assert url.endswith(".png") and client.get(url).headers["content-type"] == "image/png" and auth.OPEN.match(url)
    assert client.post("/email-templates/images", files={"file": ("logo.svg", b"<svg/>", "image/svg+xml")}).status_code == 415
    assert client.get("/e/..%2Fdaxagent.db").status_code == 404 and not auth.OPEN.match("/email-templates/preview")


@pytest.fixture
def api(temp_db, monkeypatch):  # noqa: F811
    """The services' own APIs, and an uploaded logo, on a DAXAGENT nobody else can reach."""
    monkeypatch.delenv("DAXAGENT_PUBLIC_URL", raising=False)
    data = BytesIO()
    Image.new("RGB", (4, 4)).save(data, "PNG")
    logo = designs.save_image(data.getvalue())
    thread = {"messages": [{"payload": {"headers": [{"name": "Subject", "value": "Hi"}, {"name": "Message-ID", "value": f"<{n}@x>"}]}} for n in (1, 2)]}
    call = AsyncMock(side_effect=lambda user, service, method, *a, **k: (200, thread if method == "GET" else {"id": "m1", "threadId": "t1"}))
    monkeypatch.setattr(delivery, "call", call)
    monkeypatch.setattr(sales, "gmail_call", AsyncMock(side_effect=AssertionError("Composio's action cannot carry the picture")))
    s = saved()
    s["brand"]["logo"] = logo
    return call, s, logo.removeprefix("/e/"), data.getvalue()


def test_an_uploaded_logo_travels_inside_the_email_when_nobody_can_reach_this_computer(client, api, monkeypatch):
    call, s, name, data = api
    monkeypatch.setattr(sender, "mailbox", AsyncMock(return_value="me@mine.com"))
    answer = client.post("/email-templates/test", json={"template": s["templates"][0], "brand": s["brand"], "subject": "Hi", "body": "Hello"}).json()
    assert answer == {"sent_to": "me@mine.com", "issues": []}
    mail = message_from_bytes(base64.urlsafe_b64decode(call.call_args.args[4]["raw"]), policy=default)
    page, picture = mail.iter_parts()
    assert mail["To"] == "me@mine.com" and mail["Subject"] == "[Test] Hi" and mail.get_content_type() == "multipart/related"
    assert f'src="cid:{name}"' in page.get_content() and picture["Content-ID"] == f"<{name}>" and picture.get_content() == data


def test_a_follow_up_with_a_picture_stays_in_its_conversation_and_keeps_its_files(api):
    call, _, name, _ = api
    result = asyncio.run(delivery.gmail("u", "GMAIL_REPLY_TO_THREAD", {
        "thread_id": "t1", "recipient_email": "ana@acme.com", "message_body": f'<img src="cid:{name}">', "is_html": True,
        "attachment": [{"filename": "offer.pdf", "content": base64.b64encode(b"%PDF").decode()}]}))
    sent = call.call_args.args[4]
    mail = message_from_bytes(base64.urlsafe_b64decode(sent["raw"]), policy=default)
    assert result["data"]["threadId"] == sent["threadId"] == "t1" and mail["Subject"] == "Re: Hi"
    assert mail["In-Reply-To"] == "<2@x>" and mail["References"] == "<1@x> <2@x>"
    assert [a.get_filename() for a in mail.iter_attachments()][-1] == "offer.pdf" and mail["To"] == "ana@acme.com"


def test_resend_gets_the_picture_as_an_inline_attachment(api):
    call, _, name, data = api
    asyncio.run(delivery.send_email("u", {"body": f'<img src="cid:{name}">', "is_html": True}, {"to": "ana@acme.com", "subject": "Hi"}, {"from": "news@mine.com", "key": "k"}))
    assert call.call_args.args[4]["attachments"] == [{"filename": "image1.png", "content": base64.b64encode(data).decode(), "content_id": name}]

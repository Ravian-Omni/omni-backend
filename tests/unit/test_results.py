"""What came of a campaign: each person's steps, answer and next message, where it stands, people
who come back after "not now", and replies copied to HubSpot. Every service is a stand-in (the `world` of test_schedule)."""

import asyncio
import json
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.agent_runtime import delivery, hubspot, inbox, prefs, results, schedule, watcher
from src.agent_runtime.tools import campaign
from src.database import get_handoff, list_handoffs, record_click, save_handoff, save_link, suppress_email
from src.routers import campaigns, handoffs
from tests.unit.test_leads import temp_db  # noqa: F401 - used by world
from tests.unit.test_schedule import ANA, BEN, CUSTOMER, MONDAY, SERVICE, put, start, world  # noqa: F401 - world is the fixture

LOU = {"first_name": "Lou", "last_name": "Day", "company": "Dayco", "email": "lou@dayco.com", "email_status": "verified", "state": "NY"}


def ctx(w, chat="chat-1"):
    async def emit(content):
        return None
    return SimpleNamespace(chat_id=chat, user_id="u", task_id=None, persona="inbox_agent", artifacts_dir=str(w.path), emit=emit, data_sources=set())


def run(w, days):
    """The clock goes on and everything due goes out."""
    async def go():
        for _ in range(int(days * 48)):
            await schedule.tick()
            w.now += timedelta(minutes=30)
    asyncio.run(go())


def stands(plan):
    return asyncio.run(results.standing("u", "chat-1", plan))


def seen(plan):
    return asyncio.run(results.of_campaign("u", "chat-1", plan))


def test_each_person_is_shown_with_what_they_got_answered_and_what_comes_next(world):  # noqa: F811
    plan = put(world, people=[ANA, BEN, LOU, {**LOU, "email": "x@dayco.com", "last_name": ""}])
    start(plan, gap_minutes=1)
    run(world, 0.2)

    async def replies():
        await campaign.record_reply(ctx(world), plan, "ben@bolt.com", "not_now", "snooze", message_id="r1", text="Try me in spring", thread_id="t-ben@bolt.com")
        await campaign.settle_bounces(ctx(world), plan, [{"to": "lou@dayco.com", "message_id": "b1", "subject": "Undeliverable", "from": "mailer-daemon@x", "text": "", "thread_id": "t"}])
    asyncio.run(replies())
    got = seen(plan)
    by = {p["to"]: p for p in got["people"]}
    assert {to: p["state"] for to, p in by.items()} == {"ana@acme.com": "sent", "ben@bolt.com": "replied", "lou@dayco.com": "bounced", "x@dayco.com": "left_out"}
    assert by["ana@acme.com"]["next"]["step"] == 2 and by["ben@bolt.com"]["next"] is None and by["x@dayco.com"]["why"] == "no full name"
    assert by["ben@bolt.com"]["reply"]["until"] == (MONDAY + timedelta(days=90)).date().isoformat() and by["ben@bolt.com"]["reply"]["after"] == 1
    assert got["totals"] | {"people": 4, "written": 3, "replied": 1, "bounced": 1, "left_out": 1} == got["totals"] and not got["tracked"]
    assert [(s["step"], s["written"], s["replied"]) for s in got["steps"]] == [(1, 3, 1), (2, 0, 0)]


def test_no_more_emails_please_counts_as_an_opt_out_everywhere_not_as_a_reply(world):  # noqa: F811
    plan = put(world, people=[ANA, BEN])
    start(plan, gap_minutes=1)
    run(world, 0.2)
    asyncio.run(campaign.record_reply(ctx(world), plan, "ben@bolt.com", "unsubscribe", "suppress", message_id="r1", text="Stop", thread_id="t-ben@bolt.com"))
    got, card = seen(plan), stands(plan)
    assert (got["totals"].get("replied", 0), got["steps"][0]["replied"], card["replied"]) == (0, 0, 0) and got["totals"]["unsubscribed"] == 1 and card["sent"] == 2


def test_what_the_sending_service_and_the_links_tell_is_on_the_person(world):  # noqa: F811
    plan = put(world, people=[CUSTOMER, ANA, BEN])
    start(plan, **SERVICE)
    run(world, 0.1)

    async def news():
        rows = {r["to"]: r["mail_id"] for r in await campaign.log_rows(ctx(world), plan)}
        await campaign.record_events(ctx(world), plan, {rows["cy@gmail.com"]: "opened", rows["ana@acme.com"]: "delivered"})
        await save_link({"token": "k", "url": "https://mine.com", "recipient": "ana@acme.com", "plan_id": plan, "step": 1})
        await record_click("k")
    asyncio.run(news())
    got = seen(plan)
    assert {p["to"]: p["state"] for p in got["people"]} == {"cy@gmail.com": "opened", "ana@acme.com": "clicked", "ben@bolt.com": "sent"}
    assert got["tracked"] and got["totals"] | {"written": 3, "delivered": 2, "opened": 2, "clicked": 1} == got["totals"]  # as in the steps
    assert got["steps"][0] | {"delivered": 2, "opened": 2, "clicked": 1} == got["steps"][0]  # a click was an open too


def test_a_bounce_later_on_does_not_undo_what_was_delivered():
    assert results._far([{"event": "opened"}, {"event": "bounced"}]) == delivery.RANK["opened"]


def test_the_card_in_the_chat_knows_where_the_campaign_stands(world):  # noqa: F811
    first = put(world)
    assert stands(first) | {"status": "draft", "people": 2, "messages": 2, "sent": 0, "to_answer": 0} == stands(first)
    start(first)
    run(world, 0.1)
    asyncio.run(save_handoff({"id": "h1", "user_id": "u", "chat_id": "chat-1", "plan_id": first, "contact": "ana@acme.com", "route": "answer", "reply": "Price?"}))
    asyncio.run(save_handoff({"id": "h2", "user_id": "u", "chat_id": "chat-1", "plan_id": first, "contact": "mailer-daemon@x", "route": "bounce", "reply": "x"}))
    assert stands(first) | {"status": "active", "approved": 2, "sent": 2, "to_answer": 1, "answer_first": "h1"} == stands(first)  # a bounce is nothing to answer
    asyncio.run(save_handoff({"id": "h3", "user_id": "u", "chat_id": "chat-1", "plan_id": first, "contact": "ben@bolt.com", "route": "propose_meeting", "reply": "Call me"}))
    assert stands(first) | {"to_answer": 2, "answer_first": "h3"} == stands(first)  # who wants to talk goes first
    assert {p["to"]: p["reply"]["text"] for p in seen(first)["people"] if p["reply"] and p["reply"]["open"]} == {"ana@acme.com": "Price?", "ben@bolt.com": "Call me"}


# ---- Replies


def test_a_reply_settled_alone_is_kept_and_an_away_note_never_hides_a_question(world):  # noqa: F811
    plan = put(world)
    c = ctx(world)

    async def scenario():
        await save_handoff({"id": "h1", "user_id": "u", "chat_id": "chat-1", "plan_id": plan, "contact": "ana@acme.com", "thread_id": "t1", "route": "answer", "reply": "Price?"})
        await campaign.record_reply(c, plan, "ana@acme.com", "out_of_office", "auto_reply", message_id="r1", text="I am away", thread_id="t1")
        kept = await get_handoff("h1")
        await campaign.record_reply(c, plan, "ben@bolt.com", "unsubscribe", "suppress", message_id="r2", text="Stop", thread_id="t2")
        await campaign.record_reply(c, plan, "ben@bolt.com", "question", "answer", message_id="r3", text="Wait, how much?", thread_id="t9")  # a person's: the watcher hands it over
        return kept, await list_handoffs("u", "active")
    kept, active = asyncio.run(scenario())
    assert (kept["reply"], kept["status"]) == ("Price?", "open")
    said = {p["name"]: (p["reply"]["text"], p["reply"]["open"]) for p in seen(plan)["people"] if p["reply"]}
    assert said == {"Ana Diaz": ("Price?", True), "Ben Cole": ("Stop", False)}
    assert [h["id"] for h in active] == ["h1"]


def test_a_reply_found_by_the_watcher_and_the_scheduler_at_once_is_told_once(world, monkeypatch):  # noqa: F811
    plan = put(world, people=[ANA])
    start(plan)
    asyncio.run(schedule.tick())
    world.now += timedelta(days=3)
    world.inbox["t-ana@acme.com"] = [{"sender": "Ana <ana@acme.com>", "subject": "Re: Hello", "messageId": "r1", "messageText": "Price?"}]
    real, told = campaign.fetch_replies, []

    async def slow(*a, **k):
        found = await real(*a, **k)
        await asyncio.sleep(0.05)  # both have read the mailbox before either has written
        return found

    async def handoff(c, **k):
        told.append(k["contact"])
        return {"id": "h", "contact": k["contact"], "owner": "", "notified": []}
    monkeypatch.setattr(campaign, "fetch_replies", slow)
    monkeypatch.setattr(inbox, "open_handoff", handoff)

    async def both():
        await asyncio.gather(watcher.sweep("u"), schedule.tick())
    asyncio.run(both())
    assert told == ["ana@acme.com"] and len(world.gmail) == 1  # and no follow-up went out
    assert [r["status"] for r in asyncio.run(campaign.log_rows(ctx(world), plan))] == ["sent", "replied"]


def test_not_now_comes_back_on_its_day_and_someone_who_opted_out_does_not(world, monkeypatch):  # noqa: F811
    plan, told, cards = put(world), [], []

    async def notify(user_id, handoff, owner, team):
        told.append(handoff["contact"])

    async def post(chat_id, content, task_id=None):
        cards.append((chat_id, content["handoff"]["contact"], content["handoff"]["route"]))
    monkeypatch.setattr(inbox, "notify", notify)
    monkeypatch.setattr(inbox, "post", post)

    async def scenario():
        for to in ("ana@acme.com", "ben@bolt.com"):
            await campaign.record_reply(ctx(world), plan, to, "not_now", "snooze", message_id=to, text="Later", thread_id=to)
        await suppress_email("u", "ben@bolt.com", "unsubscribe")
        world.now += timedelta(days=89)
        early = await inbox.wake()
        world.now += timedelta(days=1)
        return early, await inbox.wake(), await inbox.wake(), await list_handoffs("u", "active")
    early, back, again, active = asyncio.run(scenario())
    assert early == [] and again == [] and told == ["ana@acme.com"] and cards == [("chat-1", "ana@acme.com", "check_in")]  # DAX put it away: only now it has a card
    assert [(h["contact"], h["route"], "snooze_until" in h["read"]) for h in back] == [("ana@acme.com", "check_in", False)] and [h["contact"] for h in active] == ["ana@acme.com"]


@pytest.fixture
def client():
    app = FastAPI()
    app.include_router(campaigns.router, prefix="/campaigns")
    app.include_router(handoffs.router, prefix="/handoffs")
    return TestClient(app)


def test_the_page_puts_a_reply_away_drafts_and_sends_and_another_user_cannot(world, client, monkeypatch):  # noqa: F811
    plan, asked = put(world), []

    async def complete(system, user, **k):
        asked.append(user)
        return "Hi Ana, is now better?"
    monkeypatch.setattr(watcher.llm, "complete", complete)
    asyncio.run(save_handoff({"id": "h1", "user_id": "u", "chat_id": "chat-1", "plan_id": plan, "contact": "ana@acme.com", "thread_id": "t1", "route": "handoff", "reply": "Later", "read": {"intent": "other"}}))
    mine = {"params": {"user_id": "u"}}
    assert client.get("/handoffs/waiting", **mine).json() == {"chats": {"chat-1": 1}}
    away = client.patch("/handoffs/h1", **mine, json={"snooze_until": "2027-02-01"}).json()
    assert (away["route"], away["status"], away["read"]) == ("snooze", "done", {"intent": "other", "snooze_until": "2027-02-01"})
    assert client.get("/handoffs/waiting", **mine).json() == {"chats": {}}
    assert client.patch("/handoffs/h1", **mine, json={"status": "open"}).json()["route"] == "check_in"
    assert client.post("/handoffs/h1/draft", **mine).json()["draft"] == "Hi Ana, is now better?" and "asked to wait" in asked[0] and "1 Main St" in asked[0] and "Their name: Ana" in asked[0]
    other = {"params": {"user_id": "v"}}
    for r in (client.get("/handoffs/h1", **other), client.patch("/handoffs/h1", **other, json={"status": "done"}), client.post("/handoffs/h1/draft", **other), client.post("/handoffs/h1/card", **other),
              client.post("/handoffs/h1/send", **other, json={"body": "x"}), client.get(f"/campaigns/chat-1/{plan}/results", **other), client.get(f"/campaigns/chat-1/{plan}/standing", **other)):
        assert r.status_code == 404
    posted = AsyncMock()
    monkeypatch.setattr(inbox, "post", posted)
    assert client.post("/handoffs/h1/card", **mine).json()["id"] == "h1" and posted.await_args.args[0] == "chat-1" and posted.await_args.args[1]["type"] == "handoff"
    asyncio.run(suppress_email("u", "ana@acme.com", "unsubscribe"))
    assert client.post("/handoffs/h1/send", **mine, json={"body": "Hi"}).status_code == 409 and world.gmail == []
    assert client.get(f"/campaigns/chat-1/{plan}/results", **mine).json()["totals"]["people"] == 2


# ---- HubSpot


@pytest.mark.parametrize("known, route, made", [(True, "suppress", ["notes"]), (False, "answer", ["contacts", "notes"]), (False, "suppress", [])])
def test_a_reply_is_a_note_in_hubspot_once_and_only_people_to_answer_are_added(world, monkeypatch, known, route, made):  # noqa: F811
    plan, posted = put(world), []

    async def call(user_id, service, method, path, body=None, key="", query=None):
        assert service == "hubspot"
        if method == "GET":
            assert path.endswith("contacts/ana%40acme.com") and query == {"idProperty": "email"}
            return (200, {"id": "7"}) if known else (404, {"message": "not found"})
        posted.append((path.rsplit("/", 1)[-1], body))
        return 201, {"id": "7"}
    monkeypatch.setattr(delivery, "call", call)

    async def scenario():
        await campaign.record_reply(ctx(world), plan, "ana@acme.com", "question", route, message_id="r0", text="Off by default")
        await prefs.put("u", "inbox", {"hubspot": True})
        for _ in range(2):
            await campaign.record_reply(ctx(world), plan, "ana@acme.com", "question", route, message_id="r1", text="<b>Price?</b>", subject="Re: Hello")
            await asyncio.gather(*hubspot._tasks)
    asyncio.run(scenario())
    assert [kind for kind, _ in posted] == made
    if made:
        note = posted[-1][1]
        assert "&lt;b&gt;Price?" in note["properties"]["hs_note_body"] and note["associations"][0]["to"] == {"id": "7"}
    if "contacts" in made:
        assert posted[0][1]["properties"] == {"email": "ana@acme.com", "firstname": "Ana", "lastname": "Diaz", "company": "Acme"}


def test_what_hubspot_refused_is_said_and_the_reply_is_kept(world, monkeypatch):  # noqa: F811
    plan = put(world)

    async def call(*a, **k):
        return 403, {"message": "This app hasn't been granted all required scopes"}
    monkeypatch.setattr(delivery, "call", call)

    async def scenario():
        await prefs.put("u", "inbox", {"hubspot": True})
        row = await campaign.record_reply(ctx(world), plan, "ana@acme.com", "unsubscribe", "suppress", message_id="r1", text="Stop")
        await asyncio.gather(*hubspot._tasks)
        return row
    row, got = asyncio.run(scenario()), seen(plan)
    assert row["status"] == "replied" and "scopes" in got["hubspot_error"] and got["totals"]["unsubscribed"] == 1


# ---- The news of a reply


@pytest.mark.parametrize("env, base", [({}, "http://localhost:5123"), ({"RAILWAY_PUBLIC_DOMAIN": "dax.up.railway.app"}, "https://dax.up.railway.app"),
                                       ({"RAILWAY_PUBLIC_DOMAIN": "dax.up.railway.app", "DAXAGENT_PUBLIC_URL": "https://dax.example/"}, "https://dax.example")])
def test_the_owner_is_told_with_a_link_to_the_reply_in_its_chat(monkeypatch, env, base):
    told = []

    async def gmail(user_id, slug, args):
        told.append(args["body"])
    monkeypatch.setattr("src.agent_runtime.tools.sales.gmail_call", gmail)
    for k in ("RAILWAY_PUBLIC_DOMAIN", "DAXAGENT_PUBLIC_URL"):
        monkeypatch.delenv(k, raising=False)
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    for route in ("answer", "check_in"):
        asyncio.run(inbox.notify("u", {"id": "handoff-1", "chat_id": "chat-1", "contact": "ana@acme.com", "route": route, "reply": "Price?"},
                                 {"name": "Lee", "email": "lee@mine.com"}, {"notify_slack": False}))
    assert len(told) == 2 and all(f"{base}/#/chat/chat-1?reply=handoff-1" in text for text in told)

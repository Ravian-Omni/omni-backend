"""Campaigns that send themselves: when each message goes out, who gets none, that only what was approved is sent, and that
nobody gets a message twice or after they answered. Every mail service here is a stand-in: nothing leaves the test."""

import asyncio
import json
from collections import Counter
from datetime import UTC, date, datetime, time, timedelta
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from src import auth
from src.agent_runtime import clicks, creatives, delivery, inbox, jev, leads, postcards, prefs, schedule, sender
from src.agent_runtime.tools import sales
from src.configs.datetime_utils import DateTimeUtils
from src.database import get_schedule, list_claims, list_suppressed, save_artifact
from src.database.connection import get_db
from src.routers import campaigns, track
from tests.unit.test_leads import temp_db  # noqa: F401 - the temp_db fixture

MONDAY = datetime(2027, 1, 4, 15, 0, tzinfo=UTC)  # 10:00 in New York
BRIEF = {"sender_name": "Lee Park", "sender_company": "Mine", "postal_address": "1 Main St", "opt_out": "Reply stop to opt out."}
STEPS = [{"step": 1, "send_after_days": 0, "subject": "Hello {{company}}", "body": "Hi {{first_name}}."},
         {"step": 2, "send_after_days": 3, "subject": "Again", "body": "Still me."}]
ANA = {"first_name": "Ana", "last_name": "Diaz", "company": "Acme", "email": "ana@acme.com", "email_status": "verified", "state": "CA"}
BEN = {"first_name": "Ben", "last_name": "Cole", "company": "Bolt", "email": "ben@bolt.com", "email_status": "verified", "state": "NY"}
CUSTOMER = {"first_name": "Cy", "last_name": "Roe", "company": "Roe", "email": "cy@gmail.com"}  # the user's own list: no finder checked it
HOME = {"street": "5 Oak Ave", "city": "Reno", "state": "Nevada", "zip": "89501"}
CARD = {"step": 2, "send_after_days": 3, "channel": "direct_mail", "subject": "Come and see us", "body": "Hi {{first_name}}, we are close by."}
SERVICE = {"type": "opted_in", "consent": True, "service": "resend", "service_from": "news@mine.com"}


@pytest.fixture
def world(temp_db, tmp_path, monkeypatch):  # noqa: F811
    """One user with every service connected, a clock the test moves, and what each service was asked for."""
    w = SimpleNamespace(now=MONDAY, gmail=[], api=[], inbox={}, connected={"gmail": "a", "resend": "b", "lob": "c"}, fail=None, events={}, path=tmp_path)
    monkeypatch.setattr(DateTimeUtils, "now", staticmethod(lambda: w.now))
    monkeypatch.setattr(DateTimeUtils, "now_iso", staticmethod(lambda: w.now.isoformat()))
    monkeypatch.delenv("DAXAGENT_PUBLIC_URL", raising=False)

    async def gmail_call(user_id, slug, arguments):
        if slug == "GMAIL_FETCH_MESSAGE_BY_THREAD_ID":
            return {"successful": True, "data": {"messages": w.inbox.get(arguments["thread_id"], [])}}
        if slug == "GMAIL_FETCH_EMAILS":
            return {"successful": True, "data": {"messages": w.inbox.get("sent" if "in:sent" in arguments["query"] else "inbox", [])}}
        if isinstance(w.fail, Exception):
            raise w.fail
        if w.fail:
            return {"successful": False, "error": w.fail}
        w.gmail.append((slug, arguments))
        return {"successful": True, "data": {"id": f"m{len(w.gmail)}", "threadId": f"t-{arguments['recipient_email']}"}}

    async def call(user_id, service, method, path, body=None, key="", query=None):
        if path == "/domains":
            return 200, {"data": [{"name": "mine.com", "status": "verified"}]}
        if method == "GET":
            return 200, {"last_event": w.events.get(path.split("/")[-1], "delivered")} if path.startswith("/emails/") else {"data": []}
        w.api.append((service, path, body, key))
        if service == "lob" and body["to"]["address_zip"] == "00000":
            return 422, {"error": {"message": "address is undeliverable"}}
        return 200, {"id": f"{service}-{len(w.api)}"}

    def answers(value):
        async def answer(*a, **k):
            return value() if callable(value) else value
        return answer

    async def handoff(ctx, **k):
        return {"id": "h", "contact": k["contact"], "owner": "", "notified": []}

    monkeypatch.setattr(sales, "gmail_call", gmail_call)
    monkeypatch.setattr(delivery, "call", call)
    monkeypatch.setattr(delivery, "accounts", answers(lambda: w.connected))
    monkeypatch.setattr(sender, "mailbox", answers("me@mine.com"))
    monkeypatch.setattr(sender, "warnings", answers([]))
    monkeypatch.setattr(sender, "accepts_mail", answers(True))
    monkeypatch.setattr(inbox, "open_handoff", handoff)
    monkeypatch.setattr(jev, "configured", lambda: False)
    schedule._next.clear()
    return w


def put(w, people=(ANA, BEN), steps=STEPS, plan="plan0001", chat="chat-1"):
    """A campaign plan and its contact list, as the agents save them, in a chat of the user's."""
    async def own():
        db = await get_db()
        await db.execute("INSERT INTO chats (user_id, chat_id, collection, created_at, updated_at) VALUES ('u', ?, 'omni', '', '')", (chat,))
        await db.commit()

    asyncio.run(own())
    for id_, kind, rows, meta in ((f"campaign_plan-{plan}", "campaign_plan", [{"segment": "all", "channel": "email", "status": "draft", **s} for s in steps],
                                   {"audience_artifact_id": f"contacts-{plan}", "brief": BRIEF}),
                                  (f"contacts-{plan}", "enriched_contacts", [dict(p) for p in people], {})):
        path = w.path / f"{id_}.json"
        path.write_text(json.dumps({"rows": rows, "meta": meta}))
        asyncio.run(save_artifact({"id": id_, "chat_id": chat, "task_id": None, "persona": "x", "kind": kind, "title": "Spring", "path": str(path),
                                   "row_count": len(rows), "source": "", "created_at": "2027-01-01T00:00:00"}))
    return f"campaign_plan-{plan}"


def start(plan, chat="chat-1", **settings):
    s = schedule.Settings(start=date(2027, 1, 4), **settings)
    seen = asyncio.run(schedule.forecast("u", chat, plan, s))
    assert not seen["problems"], seen["problems"]
    asyncio.run(schedule.approve("u", chat, plan, s, seen["digest"]))
    return seen


def run(w, **later):
    """Move the clock and let the app do one round."""
    w.now += timedelta(**later)
    schedule._next.clear()
    return asyncio.run(schedule.tick())


def log(w, plan="plan0001"):
    path = w.path / f"send_log-{plan}.json"
    return [(r["to"].split("@")[0], r.get("step"), r["status"]) for r in json.loads(path.read_text())["rows"]] if path.exists() else []


def status(plan):
    row = asyncio.run(get_schedule(plan))
    return row["status"], row["note"]


# ---- When

NY, LA = "America/New_York", "America/Los_Angeles"


def planned(people, cap=25, now=MONDAY, **settings):
    s = schedule.Settings(**{"start": date(2027, 1, 4), **settings})
    c = schedule.Campaign("p", "c", s, None, "", {}, {}, {})
    c.people = [schedule.Person(f"p{i}", {}, zone, [schedule.Step(n, day, "gmail", {}) for n, day in steps], last) for i, (zone, steps, last) in enumerate(people)]
    return [(x.person.to, x.step.n, x.at) for x in schedule.timeline([c], {"gmail": schedule.Lane(cap, [])}, now)]


def test_sends_keep_to_the_gap_the_hours_the_days_and_the_daily_limit():
    out = planned([(NY, [(1, 0)], None)] * 5, cap=2, now=datetime(2027, 1, 8, 21, 50, tzinfo=UTC), gap_minutes=6)  # Friday, 16:50 in New York
    assert [at.astimezone(schedule.ZoneInfo(NY)).strftime("%a %H:%M") for _, _, at in out] == ["Fri 16:50", "Fri 16:56", "Mon 09:00", "Mon 09:06", "Tue 09:00"]


def test_a_follow_up_counts_whole_days_from_the_last_message_and_goes_before_new_people():
    late = datetime(2027, 1, 4, 21, 55, tzinfo=UTC)  # Monday 16:55
    out = planned([(NY, [(1, 0)], None), (NY, [(2, 3), (3, 4)], (late, 0))], now=datetime(2027, 1, 7, 14, 0, tzinfo=UTC))
    assert [(to, n) for to, n, _ in out] == [("p1", 2), ("p0", 1), ("p1", 3)]
    assert out[0][2] == datetime(2027, 1, 7, 14, 0, tzinfo=UTC) and out[2][2].date() == date(2027, 1, 8)


def test_each_person_is_written_to_in_the_morning_of_their_own_time_zone():
    out = planned([(LA, [(1, 0)], None), (NY, [(1, 0)], None)], now=datetime(2027, 1, 4, 5, 0, tzinfo=UTC))
    assert [(to, at.astimezone(UTC).hour) for to, _, at in out] == [("p1", 14), ("p0", 17)]


@pytest.mark.parametrize("bad", [{"opens": time(17), "closes": time(9)}, {"weekdays": []}, {"timezone": "Mars/Base"}, {"daily_cap": 5000}])
def test_settings_that_can_never_send_are_refused(bad):
    with pytest.raises(ValueError):
        schedule.Settings(**bad)


# ---- What is sent


def test_the_whole_sequence_goes_out_on_one_approval_as_it_was_forecast(world):
    plan = put(world)
    seen = start(plan)
    assert (seen["people"], seen["emails"]) == (2, 4) and seen["ends"].date() == date(2027, 1, 7)
    assert run(world) == 1 and run(world, minutes=1) == 0 and run(world, minutes=5) == 1  # five minutes between two people
    assert run(world, days=1) == 0
    assert run(world, days=2) == 1 and run(world, minutes=6) == 1
    assert log(world) == [("ana", 1, "sent"), ("ben", 1, "sent"), ("ana", 2, "sent"), ("ben", 2, "sent")]
    assert [(slug, a.get("thread_id")) for slug, a in world.gmail] == [("GMAIL_SEND_EMAIL", None)] * 2 + [
        ("GMAIL_REPLY_TO_THREAD", "t-ana@acme.com"), ("GMAIL_REPLY_TO_THREAD", "t-ben@bolt.com")]
    run(world, minutes=1)
    assert status(plan)[0] == "done" and asyncio.run(list_claims()) == []


def test_someone_who_answered_gets_nothing_more_though_nothing_watches_the_inbox(world):
    plan = put(world, people=[ANA])
    start(plan)
    run(world)
    world.inbox["t-ana@acme.com"] = [{"messageId": "r1", "sender": "Ana <ana@acme.com>", "messageText": "Tell me more", "subject": "Re: Hello"}]
    assert run(world, days=3) == 0 and log(world) == [("ana", 1, "sent"), ("ana", None, "replied")]
    run(world, minutes=1)
    assert status(plan)[0] == "done"


@pytest.mark.parametrize("edit, paused", [
    (lambda p, a: p["rows"][1].update(body="Buy now."), True), (lambda p, a: a["rows"].append({**ANA, "email": "new@acme.com"}), True),
    (lambda p, a: p["meta"]["brief"].update(goal="Demo"), False)])
def test_a_campaign_that_changed_after_the_approval_is_paused_not_sent(world, edit, paused):
    plan = put(world)
    start(plan)
    files = [world.path / f"{n}.json" for n in (plan, "contacts-plan0001")]
    payloads = [json.loads(f.read_text()) for f in files]
    edit(*payloads)
    for f, p in zip(files, payloads):
        f.write_text(json.dumps(p))
    assert run(world) == (0 if paused else 1)
    assert (status(plan)[0] == "paused") is paused and ("changed after you approved" in status(plan)[1]) is paused
    if paused:
        with pytest.raises(ValueError, match="approve it again"):
            asyncio.run(schedule.act("u", plan, "resume"))


def test_a_send_with_no_answer_that_did_go_out_is_logged_and_not_sent_again(world):
    plan = put(world, people=[ANA])
    start(plan)
    world.fail = TimeoutError("no answer")
    assert run(world) == 0 and len(asyncio.run(list_claims())) == 1
    world.fail = None
    assert run(world, minutes=1) == 0 and world.gmail == []  # it may still be under way
    world.inbox["sent"] = [{"messageId": "m9", "threadId": "t9"}]
    run(world, minutes=20)
    assert log(world) == [("ana", 1, "sent")] and world.gmail == [] and asyncio.run(list_claims()) == []


def test_a_send_with_no_answer_that_never_went_out_is_sent_once_that_is_known(world):
    plan = put(world, people=[ANA])
    start(plan)
    world.fail = TimeoutError("no answer")
    run(world)
    world.fail = None
    assert run(world, minutes=20) == 1 and log(world) == [("ana", 1, "sent")] and status(plan) == ("active", "")


def test_the_mail_service_refusing_three_times_pauses_the_campaign_and_says_why(world):
    plan = put(world, people=[ANA])
    start(plan)
    world.fail = "quota exceeded"
    assert run(world) == run(world, minutes=5) == 0 and asyncio.run(get_schedule(plan))["fails"] == 1  # it waits 15 minutes between tries
    run(world, minutes=15)
    run(world, minutes=20)
    assert status(plan)[0] == "paused" and "quota exceeded" in status(plan)[1] and log(world) == []


def test_two_campaigns_share_the_mailbox_and_its_daily_limit(world):
    a, b = put(world, people=[ANA]), put(world, people=[BEN], plan="plan0002", chat="chat-2")
    start(a, daily_cap=1)
    start(b, chat="chat-2", daily_cap=1)
    assert run(world) == 1 and run(world, hours=2) == 0 and run(world, hours=22, minutes=1) == 1
    assert log(world) == [("ana", 1, "sent")] and log(world, "plan0002") == [("ben", 1, "sent")]


def test_a_paused_campaign_sends_nothing_and_an_agent_cannot_send_a_running_one(world):
    plan = put(world, people=[ANA])
    start(plan)
    ctx = schedule.watcher.context({"chat_id": "chat-1", "path": str(world.path / "x"), "task_id": None}, "u")
    tool = next(t for t in sales.build(ctx) if t.name == "gmail_send_email")
    refused = asyncio.run(tool.handler({"to": "ana@acme.com", "subject": "Hi", "body": "Hi", "plan_id": plan, "step": 1}))
    assert "sends itself" in refused["content"][0]["text"] and world.gmail == []
    asyncio.run(schedule.act("u", plan, "pause"))
    assert run(world) == 0
    with pytest.raises(ValueError):
        asyncio.run(schedule.act("someone-else", plan, "resume"))
    asyncio.run(schedule.act("u", plan, "resume"))
    assert run(world) == 1


# ---- Who, and through what


def test_customers_may_have_free_mail_and_go_through_the_sending_service_with_an_unsubscribe_button(world):
    plan = put(world, people=[CUSTOMER, {**CUSTOMER, "email": "info@roe.com"}])
    cold = asyncio.run(schedule.forecast("u", "chat-1", plan, schedule.Settings()))
    assert cold["people"] == 0 and "nobody to send to" in cold["problems"][0]
    unsaid = asyncio.run(schedule.forecast("u", "chat-1", plan, schedule.Settings(type="opted_in")))
    assert unsaid["people"] == 1 and "shared or role inbox" in unsaid["held"][0]["why"] and "agreed" in unsaid["problems"][0]
    start(plan, **SERVICE, daily_cap=500)
    assert run(world) == 1 and world.gmail == []
    service, path, body, key = world.api[0]
    assert (service, path, body["from"], body["to"], body["reply_to"]) == ("resend", "/emails", "Lee Park <news@mine.com>", ["cy@gmail.com"], "me@mine.com")
    assert body["headers"] == {"List-Unsubscribe": "<mailto:me@mine.com?subject=unsubscribe>"} and "Reply stop" in body["text"] and key.endswith("/1/cy@gmail.com")
    sending = asyncio.run(prefs.get("u", "sending"))
    assert (sending["daily_cap"], sending["service_daily_cap"], sending["service_from"]) == (25, 500, "news@mine.com")


@pytest.mark.parametrize("settings, connected, why", [
    ({**SERVICE, "type": "prospects"}, None, "does not allow"), ({**SERVICE, "service_from": "a@other.com"}, None, "not verified"),
    (SERVICE, {"resend": "b"}, "Replies cannot be seen"), ({}, {}, "Gmail is not connected")])
def test_what_stops_an_approval(world, settings, connected, why):
    plan = put(world)
    world.connected = world.connected if connected is None else connected
    s = schedule.Settings(start=date(2027, 1, 4), **settings)
    seen = asyncio.run(schedule.forecast("u", "chat-1", plan, s))
    assert why in " ".join(seen["problems"])
    with pytest.raises(ValueError):
        asyncio.run(schedule.approve("u", "chat-1", plan, s, seen["digest"]))
    assert asyncio.run(get_schedule(plan)) is None


@pytest.mark.parametrize("subject, text, more", [("Re: Hello Roe", "Yes please", 0), ("unsubscribe", "", 0), ("About my invoice", "Where is it?", 1)])
def test_replies_to_service_emails_are_found_by_sender_and_subject(world, subject, text, more):
    start(put(world, people=[CUSTOMER]), **SERVICE)
    run(world)
    world.inbox["inbox"] = [{"messageId": "r1", "threadId": "t5", "sender": "Cy <cy@gmail.com>", "subject": subject, "messageText": text}]
    assert run(world, days=3) == more
    assert asyncio.run(list_suppressed("u")) == ({"cy@gmail.com"} if subject == "unsubscribe" else set())


def test_the_page_shows_what_became_of_the_emails_and_a_spam_mark_ends_them(world, monkeypatch):
    plan = put(world, people=[CUSTOMER, {**CUSTOMER, "email": "di@gmail.com"}, {**CUSTOMER, "email": "ed@gmail.com"}])
    start(plan, **SERVICE)
    for _ in range(3):
        run(world, seconds=3)
    schedule._asked.clear()

    async def emails(user_id, since, pages=50):
        for i, e in enumerate(("opened", "delivered", "complained"), 1):
            yield {"id": f"resend-{i}", "last_event": e}

    monkeypatch.setattr(delivery, "emails", emails)
    asyncio.run(schedule.refresh("u", "chat-1", plan))
    seen = asyncio.run(schedule.forecast("u", "chat-1", plan, schedule.Settings(**SERVICE), running=True))
    assert seen["results"] == {"delivered": 2, "opened": 1} and seen["replied"] == 1 and len(asyncio.run(list_suppressed("u"))) == 1


def test_a_bounce_the_service_reports_stops_the_person(world):
    start(put(world, people=[CUSTOMER]), **SERVICE)
    run(world)
    world.events["resend-1"] = "bounced"
    assert run(world, days=3) == 0 and log(world)[-1] == ("cy", None, "bounced") and asyncio.run(list_suppressed("u")) == {"cy@gmail.com"}


def test_a_postcard_goes_to_those_with_an_address_and_everyone_keeps_their_emails(world):
    lost = {**BEN, **HOME, "first_name": "Lou", "email": "lou@bolt.com", "zip": "00000"}
    plan = put(world, people=[{**ANA, **HOME}, BEN, lost], steps=[STEPS[0], CARD, {**STEPS[1], "step": 3, "send_after_days": 9}])
    seen = start(plan, gap_minutes=1)
    assert (seen["emails"], seen["postcards"]) == (6, 2) and seen["no_card"] == [{"why": "postcard: no street, city, ZIP code", "people": 1}]
    for later in ({}, {"minutes": 2}, {"minutes": 2}, {"days": 3}, {"minutes": 1}, {"days": 7}, {"minutes": 2}, {"minutes": 2}, {"minutes": 2}):
        run(world, **later)
    _, path, card, key = world.api[0]
    assert card["to"] == {"name": "Ana Diaz", "company": "Acme", "address_line1": "5 Oak Ave", "address_city": "Reno", "address_state": "NV",
                          "address_zip": "89501", "address_country": "US"}
    assert (path, card["size"], card["use_type"], card["metadata"]) == ("/postcards", "4x6", "marketing", {"dax": key})
    assert "Come and see us" in card["front"] and "Hi Ana, we are close by." in card["back"]
    assert Counter((n, s) for _, n, s in log(world)) == {(1, "sent"): 3, (2, "sent"): 1, (2, "skipped"): 1, (3, "sent"): 3}
    assert status(plan)[0] == "done"
    assert asyncio.run(leads.proven("chat-1")) == {"ana@acme.com", "ben@bolt.com", "lou@bolt.com"}


@pytest.mark.parametrize("row, why", [({"zip": "1234"}, ""), ({"street": "5 Oak Ave, Reno, NV 89501"}, ""), ({"state": "Ontario"}, "US state"), ({"street": "5 O** Ave"}, "masked")])
def test_a_postal_address_is_checked_before_anything_is_printed(row, why):
    to, issues = postcards.address({**ANA, **HOME, **row})
    assert why in "".join(issues) and bool(why) == bool(issues)
    assert why or (to["address_line1"], len(to["address_zip"])) == ("5 Oak Ave", 5)


def test_a_card_that_does_not_fit_or_whose_picture_has_no_link_is_held():
    m = creatives.message({**CARD, "body": "word " * 90, "inline_image": "c1"}, {**ANA, **HOME}, BRIEF, {"c1": {"id": "c1", "url": "", "mime": "image/png", "name": "x"}})
    held = "; ".join(creatives.blocking(m["issues"]))
    assert "90 words" in held and "the picture needs a public https link" in held


def test_an_unfinished_card_stops_the_approval_instead_of_being_left_out_for_everyone(world):
    plan = put(world, people=[{**ANA, **HOME}, BEN], steps=[STEPS[0], {**CARD, "body": ""}])
    seen = asyncio.run(schedule.forecast("u", "chat-1", plan, schedule.Settings()))
    assert seen["problems"] == ["Step 2, the postcard: it needs a headline and a message"]


# ---- The doors


@pytest.fixture
def client():
    app = FastAPI()
    app.include_router(campaigns.router, prefix="/campaigns")
    app.include_router(track.router, prefix="/r")
    app.include_router(track.unsubscribe, prefix="/u")
    return TestClient(app)


def test_the_page_approves_what_it_showed_and_another_user_sees_nothing(world, client):
    plan = put(world)
    url, mine = f"/campaigns/chat-1/{plan}/schedule", {"params": {"user_id": "u"}}
    shown = client.get(url, **mine).json()
    assert shown["schedule"] is None and shown["forecast"]["people"] == 2
    body = {"settings": {**shown["settings"], "start": "2027-01-04"}, "digest": "something else"}
    assert client.post(url, **mine, json=body).status_code == 409
    done = client.post(url, **mine, json={**body, "digest": shown["forecast"]["digest"]}).json()
    assert done["schedule"]["status"] == "active" and not done["schedule"]["changed"]
    assert client.get(url, params={"user_id": "v"}).status_code == 404 and client.post(f"{url}/stop", params={"user_id": "v"}).status_code == 404
    assert client.post(f"{url}/pause", **mine).json()["schedule"]["status"] == "paused"
    assert client.post(f"{url}/clear-bounces", **mine).status_code == 200
    assert all(s["status"] == "approved" for s in json.loads((world.path / f"{plan}.json").read_text())["rows"])


def test_opening_the_unsubscribe_link_only_asks_and_pressing_it_stops_the_emails(temp_db, client, monkeypatch):  # noqa: F811
    monkeypatch.setenv("DAXAGENT_PUBLIC_URL", "https://dax.example.com")
    headers = asyncio.run(delivery.unsubscribe_headers("u", "Cy@gmail.com", "p", 1, "Hi", "me@mine.com"))
    path = headers["List-Unsubscribe"].split(">")[0].removeprefix(f"<{clicks.base()}")
    assert headers["List-Unsubscribe-Post"] == "List-Unsubscribe=One-Click" and auth.OPEN.match(path)
    assert "cy@gmail.com" in client.get(path).text and asyncio.run(list_suppressed("u")) == set()  # mail scanners open every link
    assert client.get(path.replace("/u/", "/r/")).status_code == 404
    assert client.post(path, data={"List-Unsubscribe": "One-Click"}).status_code == 200
    assert asyncio.run(list_suppressed("u")) == {"cy@gmail.com"}

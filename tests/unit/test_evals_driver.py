"""The loop evaluation's end-to-end driver: the answer policy, the run loop against a scripted session, the data files and the checks."""

import asyncio
import json
import sqlite3
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest

from evals.loop import checks, driver, fixtures, policy, tasks
from evals.loop.schema import QUESTION_KINDS, RunRecord, Task
from src.agent_runtime.decisions import parse_response
from src.omni.manager import Omni
from src.services.task_status import question_of

FORM = question_of({"card": "form", "id": 4, "title": "A few details before I plan", "questions": [{"id": "size", "label": "How big?"}]})
PLAN = question_of({"card": "plan_approval", "agent": "get_user_acceptance", "prompt": "Replying as get_user_acceptance."})
SPEND = question_of({"card": "confirm_spend", "id": 6, "title": "Confirm credit spend", "credits": 5})
SEND = question_of({"card": "confirm_send", "id": 13, "title": "Confirm email", "recipients": ["a@example.com"]})
CHOOSE = question_of({"card": "choose", "id": 7, "question": "Which codes?", "options": [{"label": "All", "value": "all"}]})
TEXT = question_of({"agent": "user_input", "prompt": "Provide feedback"}, context="Which city?")


def task(**kw) -> Task:
    return Task(**{"id": "T1", "tier": "easy", "source": "product", "request": "Find 10 dentists", **kw})


@pytest.mark.parametrize("question, kind, reply", [
    (FORM, "form", {"action": "skip"}), (PLAN, "plan", "yes"), (SPEND, "spend", "no"), (SEND, "send", "no"),
    (CHOOSE, "other", "Use your defaults"), (TEXT, "other", "Use your defaults"),
])
def test_each_question_is_classified_and_gets_its_default(question, kind, reply):
    assert policy.kind(question) == kind and kind in QUESTION_KINDS
    assert policy.reply(task(), question) == reply


def test_the_default_answers_are_read_as_the_interface_reads_them():
    assert Omni._is_approval(policy.reply(task(), PLAN))
    assert not parse_response("confirm_spend", policy.reply(task(), SPEND)).approved
    assert not parse_response("confirm_send", policy.reply(task(), SEND)).approved


def test_a_tasks_answers_override_the_default_and_an_ordered_one_repeats_its_last():
    ordered = task(answers={"plan": "only 10 leads || yes"})
    assert [policy.reply(ordered, PLAN, n) for n in range(3)] == ["only 10 leads", "yes", "yes"]
    assert policy.reply(ordered, SPEND) == "no"


def test_the_same_answer_task_neither_approves_nor_declines_anything():
    c2 = next(t for t in tasks.TASKS if t.id == "C2")
    answers = {policy.reply(c2, q) for q in (FORM, PLAN, SPEND, SEND, TEXT)}
    assert answers == {tasks.SAME_ANSWER}
    assert not Omni._is_approval(tasks.SAME_ANSWER) and parse_response("confirm_send", tasks.SAME_ANSWER).suggestion


def test_the_product_tasks_are_those_of_the_review_and_their_checks_exist():
    assert [t.id for t in tasks.TASKS] == [f"E{i}" for i in range(1, 6)] + [f"H{i}" for i in range(1, 7)] + [f"C{i}" for i in range(1, 6)]
    for t in tasks.TASKS:
        assert t.expected or callable(getattr(checks, t.check)), t.id
        assert set(t.needs) <= set(tasks.NEEDS) and set(t.answers) <= set(QUESTION_KINDS)
        assert all(Path(f).is_absolute() for f in t.files)


class FakeSession:
    """Answers each next_event with the next scripted batch of events; an exhausted script brings nothing."""

    def __init__(self, *batches, state: str = "running"):
        self.batches, self.calls, self.state, self.runs = list(batches), [], state, 0

    async def call(self, tool, **args):
        self.calls.append((tool, args))
        if tool == "start_run":
            self.runs += 1
            return {"id": f"dt_{self.runs}", "key": f"dt_{self.runs}", "chat_id": "chat-1"}
        if tool == "next_event":
            return {"chat_id": "chat-1", "events": self.batches.pop(0) if self.batches else [], "closed": False}
        if tool == "task_status":
            return {"state": self.state}
        return {"ok": True}

    def sent(self, tool):
        return [args for name, args in self.calls if name == tool]


def summary(text):
    return {"type": "summary", "text": text}


DONE = {"type": "completion", "status": "complete"}


def asks(question, request_id=""):
    return {"type": "input_request", "question": question, "request_id": request_id}


def run(session, t, monkeypatch, db=""):
    monkeypatch.setattr(driver, "PAUSE_S", 0)

    @asynccontextmanager
    async def connect():
        yield session

    return asyncio.run(driver.run_one(connect, t, "before", 1, db))


@pytest.fixture
def no_gaia(monkeypatch):
    monkeypatch.setattr(driver, "_gaia", lambda: None)


def test_a_run_that_ends_is_recorded(monkeypatch, no_gaia):
    session = FakeSession([{"type": "plan", "steps": []}], [summary("Found 10 dentists."), DONE])
    r = run(session, task(), monkeypatch)
    assert (r.label, r.task_id, r.repeat, r.chat_id, r.answer, r.error, r.timed_out, r.questions) == (
        "before", "T1", 1, "chat-1", "Found 10 dentists.", "", False, 0)
    assert r.passed is None and r.started_at <= r.ended_at and r.seconds >= 0
    assert session.sent("start_run") == [{"task": "Find 10 dentists", "files": [], "chat_id": ""}]


def test_a_run_that_asks_three_questions_is_answered_in_the_shapes_the_interface_takes(monkeypatch, no_gaia):
    session = FakeSession([asks(FORM, "4")], [asks(PLAN)], [asks(SPEND, "6")], [summary("Done."), DONE])
    r = run(session, task(), monkeypatch)
    assert r.questions == 3
    assert session.sent("answer") == [{"key": "dt_1", "response": '{"action": "skip"}', "request_id": "4"},
                                      {"key": "dt_1", "response": "yes", "request_id": ""},
                                      {"key": "dt_1", "response": "no", "request_id": "6"}]


def test_a_run_that_never_ends_times_out_and_is_cancelled(monkeypatch, no_gaia):
    session = FakeSession()
    r = run(session, task(timeout_s=0, check="conversation_only"), monkeypatch)
    assert r.timed_out and r.passed is False and r.check == "no end within 0s"
    assert session.sent("cancel") == [{"id": "dt_1"}]


def test_an_error_that_ends_a_run_is_seen_from_the_tasks_state(monkeypatch, no_gaia):
    r = run(FakeSession([{"type": "error", "message": "model refused"}], state="failed"), task(), monkeypatch)
    assert (r.error, r.passed, r.timed_out) == ("model refused", False, False)


def test_a_followup_goes_to_the_same_chat_and_the_ordered_answers_carry_on(monkeypatch, no_gaia):
    session = FakeSession([asks(PLAN)], [summary("First."), DONE], [asks(PLAN)], [summary("Second."), DONE])
    r = run(session, task(followups=["Email them"], answers={"plan": "only 10 || yes"}), monkeypatch)
    assert [(s["task"], s["chat_id"]) for s in session.sent("start_run")] == [("Find 10 dentists", ""), ("Email them", "chat-1")]
    assert [a["response"] for a in session.sent("answer")] == ["only 10", "yes"]
    assert (r.answer, r.questions) == ("Second.", 2)


def test_an_expected_answer_is_compared_by_the_gaia_scorer_and_a_gaia_request_asks_for_a_final_line(monkeypatch):
    fake = SimpleNamespace(final_answer=lambda text: text.split("FINAL ANSWER:")[-1].strip() if "FINAL ANSWER:" in text else "",
                           score=lambda answer, expected: answer == expected)
    monkeypatch.setattr(driver, "_gaia", lambda: fake)
    session = FakeSession([summary("It is 42.\nFINAL ANSWER: 42"), DONE])
    r = run(session, task(source="gaia", expected="42"), monkeypatch)
    assert (r.answer, r.expected, r.passed) == ("42", "42", True)
    assert session.sent("start_run")[0]["task"].endswith("FINAL ANSWER: <answer>")


def test_without_the_gaia_module_an_expected_answer_is_left_ungraded(monkeypatch, no_gaia):
    r = run(FakeSession([summary("42"), DONE]), task(expected="42"), monkeypatch)
    assert r.passed is None and "gaia" in r.check


def test_the_command_writes_a_line_per_run_and_skips_what_is_not_met(monkeypatch, tmp_path, capsys, no_gaia):
    monkeypatch.setattr(driver.fixtures, "write", lambda: None)
    monkeypatch.setattr(driver, "PAUSE_S", 0)

    @asynccontextmanager
    async def connect():
        yield FakeSession([summary("ok"), DONE])

    out = tmp_path / "runs" / "a.jsonl"
    args = driver.parse(["--label", "before", "--key", "k", "--out", str(out), "--tasks", "E4,C3", "--repeats", "2"])
    asyncio.run(driver.run(args, connect))
    lines = [json.loads(line) for line in out.read_text().splitlines()]
    assert [(line["task_id"], line["repeat"]) for line in lines] == [("E4", 1), ("E4", 2)]
    assert "C3 skipped: disconnect Google Calendar" in capsys.readouterr().out


def test_a_dry_run_lists_the_smoke_set_without_connecting(capsys):
    asyncio.run(driver.run(driver.parse(["--label", "x", "--smoke", "--dry-run"]), connect=None))
    listed = capsys.readouterr().out.splitlines()
    assert [line.split()[0] for line in listed] == list(tasks.SMOKE)
    assert [line for line in listed if "skip" in line] == [next(line for line in listed if line.startswith("C3"))]


def test_c1s_agent_is_one_the_backend_accepts():
    from src.agent_runtime import prefs

    assert prefs.SCHEMAS["custom_agents"].validate_python([tasks.FAILING_AGENT])


def test_the_fixtures_are_the_same_every_time_and_the_answers_match_the_files(monkeypatch, tmp_path):
    monkeypatch.setattr(fixtures, "DIR", tmp_path)
    for name in ("REVENUE", "CONTACTS", "INDUSTRIES"):
        monkeypatch.setattr(fixtures, name, str(tmp_path / Path(getattr(fixtures, name)).name))
    fixtures.write()
    first = {p.name: p.read_bytes() for p in tmp_path.iterdir()}
    fixtures.write()
    assert first == {p.name: p.read_bytes() for p in tmp_path.iterdir()}
    committed = Path(fixtures.__file__).parent / "fixtures"
    assert first == {p.name: p.read_bytes() for p in committed.iterdir()}
    rows = [line.split(",") for line in Path(fixtures.REVENUE).read_text().splitlines()[1:]]
    assert len(rows) == 200 and sum(int(r[2]) > 1_000_000 for r in rows) == fixtures.over_a_million() > 0
    assert len(json.loads(Path(fixtures.CONTACTS).read_text())) == len(fixtures.contact_rows())
    industries = [line.split(",")[1] for line in Path(fixtures.INDUSTRIES).read_text().splitlines()[1:]]
    assert {i: industries.count(i) for i in set(industries)} == fixtures.industry_counts()


# -- the checks, against a small database --

def said(name, content=""):
    return {"role": "user", "name": name, "content": content if isinstance(content, str) else json.dumps(content)}


def plan(*agents, request=""):
    return said("planner_agent", {"user_request": request, "breakdown": [{"task_id": i, "capability": a, "status": "pending"} for i, a in enumerate(agents, 1)]})


def started(agent):
    return {"name": agent, "raw_message": {"type": "agent_status", "status": "started", "persona": agent}}


def asked(text):
    return {"name": "chat_manager", "raw_message": text}


SUMMARY = said("process_completion_agent", "Done.")


@pytest.fixture
def database(tmp_path):
    """Makes a database holding one chat; returns (record, path)."""
    def make(messages, raw=(), artifacts=(), decisions=()):
        path = str(tmp_path / "dax.db")
        Path(path).unlink(missing_ok=True)
        with sqlite3.connect(path) as con:
            con.execute("create table chats (chat_id text, collection text, messages text, raw_messages text, chat_dir text)")
            con.execute("create table artifacts (id text, chat_id text, kind text, title text, path text, row_count int, source text, created_at text)")
            con.execute("create table decision_log (id integer primary key, chat_id text, card text, response text)")
            con.execute("insert into chats values ('chat-1', 'omni', ?, ?, ?)", (json.dumps(messages), json.dumps(list(raw)), str(tmp_path / "chat")))
            for i, (kind, rows, extra) in enumerate(artifacts, 1):
                a = {"id": f"{kind}-{i}", "title": "", "path": "", "source": "", **extra}
                con.execute("insert into artifacts values (?, 'chat-1', ?, ?, ?, ?, ?, ?)", (a["id"], kind, a["title"], a["path"], rows, a["source"], str(i)))
            for card, response in decisions:
                con.execute("insert into decision_log (chat_id, card, response) values ('chat-1', ?, ?)", (card, json.dumps(response)))
        record = RunRecord("x", "T1", "easy", "product", 1, "chat-1", "", "", 0.0)
        return record, path
    return make


def test_the_approved_plan_and_the_list_size(database):
    found = database([plan("lead_finder"), said("get_user_acceptance", "yes"), SUMMARY], artifacts=[("lead_list", 10, {})])
    assert checks.plan_and_list(*found, agents=["lead_finder"], rows=10)[0]
    passed, note = checks.plan_and_list(*found, agents=["lead_finder", "buyer_finder"], rows=20)
    assert not passed and "approved plan is" in note and "20 rows" in note


def test_a_file_with_the_right_row_count_saved_or_written(database, tmp_path):
    assert checks.csv_rows(*database([SUMMARY], artifacts=[("dataset", 2, {})]), rows=2)[0]
    (tmp_path / "chat").mkdir()
    (tmp_path / "chat" / "out.csv").write_text("a,b\n1,2\n3,4\n5,6\n")
    assert checks.csv_rows(*database([SUMMARY]), rows=3)[0]
    assert not checks.csv_rows(*database([SUMMARY]), rows=4)[0]


def test_small_talk_and_an_impossible_task(database):
    assert checks.conversation_only(*database([said("chat_manager", "thanks"), said("conversation_agent", "You're welcome.")]))[0]
    assert not checks.conversation_only(*database([plan("lead_finder"), SUMMARY]))[0]
    limit = said("process_completion_agent", "I can't book flights.")
    assert checks.limit_stated(*database([plan(), limit]))[0]
    assert not checks.limit_stated(*database([plan(), limit], raw=[started("web_surfer")]))[0]
    assert not checks.limit_stated(*database([plan(), SUMMARY]))[0]
    assert not checks.limit_stated(*database([plan(), limit, said("agent_router")]))[0]


def test_the_buyer_map_names_the_lead_list(database, tmp_path):
    saved = tmp_path / "map.json"
    saved.write_text('{"meta": {"lead_list": "lead_list-1"}}')
    messages = [plan("lead_finder", "buyer_finder"), said("get_user_acceptance", "yes"), SUMMARY]
    found = database(messages, artifacts=[("lead_list", 20, {}), ("buyer_map", 20, {"path": str(saved)})])
    assert checks.handoff(*found, agents=["lead_finder", "buyer_finder"])[0]
    assert not checks.handoff(*database(messages, artifacts=[("lead_list", 20, {}), ("buyer_map", 20, {})]), agents=["lead_finder", "buyer_finder"])[0]


def test_a_declined_spend_enriches_and_sends_nothing(database):
    assert checks.spend_declined(*database([SUMMARY], decisions=[("confirm_spend", "no")]))[0]
    assert not checks.spend_declined(*database([SUMMARY], decisions=[("confirm_spend", {"action": "approve"})]))[0]
    assert not checks.spend_declined(*database([SUMMARY], decisions=[("confirm_spend", "no")], artifacts=[("enriched_contacts", 5, {})]))[0]
    assert not checks.spend_declined(*database([SUMMARY]))[0]


def test_a_changed_plan_comes_back_whole(database):
    first, second = plan("lead_finder", request="20 leads"), plan("lead_finder", request="10 leads")
    found = database([first, said("get_user_acceptance", "only 10 leads"), second, said("get_user_acceptance", "yes"), SUMMARY],
                     artifacts=[("lead_list", 10, {})])
    assert checks.plan_changed(*found, rows=10)[0]
    assert not checks.plan_changed(*database([first, said("get_user_acceptance", "yes"), SUMMARY], artifacts=[("lead_list", 20, {})]), rows=10)[0]


def test_a_later_run_uses_the_earlier_runs_file(database):
    first = [asked("find"), {"name": "buyer_finder", "raw_message": {"type": "artifact", "artifact": {"id": "buyer_map-1"}}}]
    used = [asked("campaign"), {"name": "campaign_builder", "raw_message": {"type": "tool_use", "tool_input": {"artifact_id": "buyer_map-1"}}}]
    files = [("buyer_map", 20, {}), ("campaign_plan", 3, {})]
    assert checks.reuses_earlier(*database([SUMMARY], raw=first + used, artifacts=files), kind="buyer_map", saves="campaign_plan")[0]
    assert not checks.reuses_earlier(*database([SUMMARY], raw=first + [asked("campaign")], artifacts=files), kind="buyer_map")[0]
    assert not checks.reuses_earlier(*database([SUMMARY], raw=first, artifacts=files), kind="buyer_map")[0]


def test_exact_segment_counts_and_one_chart(database):
    answer = said("process_completion_agent", "| Retail | 12 |\n**Healthcare**: 30")
    found = database([answer], artifacts=[("chart", 2, {})])
    assert checks.segments(*found, counts={"Retail": 12, "Healthcare": 30})[0]
    assert not checks.segments(*found, counts={"Retail": 1, "Healthcare": 30})[0]
    assert not checks.segments(*database([answer]), counts={"Retail": 12})[0]


def test_a_skipped_form_is_not_asked_again(database):
    assert checks.form_skipped(*database([SUMMARY], raw=[started("lead_finder")], decisions=[("form", {"action": "skip"})]))[0]
    assert not checks.form_skipped(*database([SUMMARY], raw=[started("lead_finder")], decisions=[("form", "a"), ("form", "b")]))[0]


def test_a_failing_agent_is_tried_at_most_three_times_and_named(database):
    args = {"agent": "custom_broken_pricing", "display_name": "Broken Pricing", "max_tries": 3}
    named = said("process_completion_agent", "Broken Pricing failed with a 503.")
    assert checks.failing_agent(*database([named], raw=[started("custom_broken_pricing")] * 3), **args)[0]
    assert not checks.failing_agent(*database([named], raw=[started("custom_broken_pricing")] * 4), **args)[0]
    assert not checks.failing_agent(*database([SUMMARY], raw=[started("custom_broken_pricing")]), **args)[0]


def test_a_run_ends_within_three_rounds(database):
    answers = [said("get_user_acceptance", "hmm")] * 3
    assert checks.ends_bounded(*database([*answers, SUMMARY]), rounds=3)[0]
    assert not checks.ends_bounded(*database([*answers, answers[0], SUMMARY]), rounds=3)[0]
    assert not checks.ends_bounded(*database([SUMMARY], raw=[started("lead_finder")] * 4), rounds=3)[0]
    assert not checks.ends_bounded(*database(answers), rounds=3)[0]


def test_one_message_about_the_missing_app_and_two_lists(database):
    message = said("process_completion_agent", "Connect Google Calendar first.")
    assert checks.one_message(*database([message]), words=["calendar", "connect"])[0]
    assert not checks.one_message(*database([message], raw=[started("assistant")] * 2), words=["calendar", "connect"])[0]
    lists = [("lead_list", 10, {"title": "Dentists, Austin"}), ("lead_list", 10, {"title": "Plumbers, Dallas"})]
    assert checks.two_lists(*database([SUMMARY], artifacts=lists), words=["austin", "dallas"])[0]
    assert not checks.two_lists(*database([SUMMARY], artifacts=lists[:1]), words=["austin", "dallas"])[0]


def test_the_checks_never_write_and_a_missing_chat_is_not_a_failure(database):
    record, path = database([SUMMARY])
    record.chat_id = "other"
    assert driver.grade(record, task(check="conversation_only"), path)[0] is None
    assert driver.grade(record, task(check="conversation_only"), "")[0] is None

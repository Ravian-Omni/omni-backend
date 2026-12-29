import json
import sqlite3
from datetime import datetime, timedelta, timezone

import pytest

from evals.loop import metrics, report
from evals.loop.schema import RunRecord


def said(name, content=""):
    return {"role": "user", "name": name, "content": content if isinstance(content, str) else json.dumps(content)}


def step(task_id, capability, text, status="pending"):
    return {"task_id": task_id, "capability": capability, "task": text, "status": status}


def plan(*steps):
    return said("planner_agent", {"breakdown": list(steps), "overall_status": "in_progress"})


def aligner(answer="agent_router", **extra):
    return said("agent_aligner", {"final_answer": answer, **extra})


def router(*assignments, **extra):
    return said("agent_router", {"task_assignments": list(assignments), **extra})


def assign(task_id, capability, text):
    return {"task_id": task_id, "capability": capability, "task": text}


request, approval, result, wrap_up = said("chat_manager", "go"), said("get_user_acceptance", "yes"), said("agent_executor", "done"), said("process_completion_agent", "ok")
LEADS, BUYERS = step(1, "lead_finder", "Find leads"), step(2, "buyer_finder", "Find owners")


def clean_run():
    """Two steps as approved; the router keeps the first step's text and rewrites the second's."""
    return [
        request,
        said("judge_question", {}),
        plan(LEADS, BUYERS),
        approval,
        aligner(),
        router(assign(1, "lead_finder", "Find leads")),
        result,
        plan(LEADS, BUYERS),
        aligner(),
        router(assign(2, "buyer_finder", "Find the owners of those leads")),
        result,
        plan(LEADS, BUYERS),
        wrap_up,
    ]


def repeating_run():
    """One agent twelve times over, then a router turn with nothing to run."""
    turn = [aligner(), router(assign(1, "campaign_builder", "Build it")), result, plan(step(1, "campaign_builder", "Build it"))]
    return [request, plan(step(1, "campaign_builder", "Build it")), approval, *turn * 12, aligner("manual_verification"), router()]


def unapproved_run():
    """An empty first plan, a retried one, and an agent run nobody approved."""
    return [request, plan(), plan(LEADS), aligner(), router(assign(1, "web_surfer", "Find leads")), result, wrap_up]


def code_run():
    """Newer code: the aligner and the router are decided without a model."""
    by_code = {"decided_by": "code"}
    return [request, plan(LEADS), approval, aligner(**by_code), router(assign(1, "lead_finder", "Find leads"), **by_code), result, plan(LEADS, BUYERS), wrap_up]


CHATS = {"clean": clean_run(), "repeat": repeating_run(), "unapproved": unapproved_run(), "code": code_run()}
CALLS = [  # chat, stage, input tokens, seconds after the chat began
    ("clean", "planner_agent", 1000, 0),
    ("clean", "agent_aligner", 2000, 2),
    ("clean", "agent_router", 3000, 5),
    ("clean", "planner_agent", 4000, 60),
    ("clean", "agent_router", 5000, 63),
    ("repeat", "planner_agent", 9000, 0),
    ("repeat", "agent_aligner", 100, 4),
    ("repeat", "agent_router", 200, 9),
]


@pytest.fixture
def path(tmp_path):
    file = tmp_path / "history.db"
    db = sqlite3.connect(file)
    db.execute("create table chats (chat_id text, collection text, messages text, raw_messages text, created_at text, updated_at text)")
    db.execute("create table token_usage (id integer primary key, chat_id text, agent_name text, input_tokens int, output_tokens int, capability text, created_at text)")
    for i, (chat_id, messages) in enumerate(CHATS.items()):
        day = f"2026-12-0{i + 1}T00:00:00+00:00"
        ended = [{"role": "assistant", "name": "run_end", "raw_message": {"type": "run_end", "reason": "summary", "error": ""}}] if chat_id == "code" else []
        db.execute("insert into chats values (?, 'omni', ?, ?, ?, ?)", (chat_id, json.dumps(messages), json.dumps(ended), day, day))
    start = datetime(2026, 12, 1, tzinfo=timezone.utc)
    for chat_id, stage, tokens, seconds in CALLS:
        row = (chat_id, stage, tokens, 1, "omni", (start + timedelta(seconds=seconds)).isoformat())
        db.execute("insert into token_usage (chat_id, agent_name, input_tokens, output_tokens, capability, created_at) values (?, ?, ?, ?, ?, ?)", row)
    db.commit()
    db.close()
    return str(file)


def of(path, *chats):
    return metrics.summary(metrics.connect(path), chat_ids=chats or None)


def share(value, count, total):
    return {"share": value, "count": count, "of": total}


def test_a_run_starts_at_each_request_and_can_be_picked_by_chat_or_date(path):
    db = metrics.connect(path)
    assert [r["chat_id"] for r in metrics.runs(db)] == ["clean", "repeat", "unapproved", "code"]
    assert [r["chat_id"] for r in metrics.runs(db, since="2026-12-03")] == ["unapproved", "code"]
    assert [r["chat_id"] for r in metrics.runs(db, chat_ids=["clean"])] == ["clean"]
    assert metrics.runs(db, chat_ids=[]) == []
    with pytest.raises(sqlite3.OperationalError):
        db.execute("delete from chats")


def test_the_performance_of_a_clean_run(path):
    performance = of(path, "clean")["performance"]
    assert performance["turns_per_agent_run"] == {"ratio": 4.5, "turns": 9, "agent_runs": 2}
    assert performance["handoff_seconds"] == {"median_s": 4.0, "samples": 2}  # 5 s through the aligner, 3 s without it
    assert performance["prompt_tokens"] == {"largest": 5000, "median": 3000, "calls": 5}
    assert (performance["most_runs_of_one_agent"], performance["most_agent_runs"]) == (1, 2)
    assert performance["stalled_runs"] == {"count": 0, "of": 1, "longest": 10}  # the ten messages after the first plan: this made-up run never changes a status


def test_an_agent_repeated_twelve_times_with_no_step_finished_is_a_stalled_run(path):
    found = of(path, "repeat")
    assert found["performance"]["most_runs_of_one_agent"] == 12
    assert found["performance"]["most_agent_runs"] == 12
    assert found["performance"]["stalled_runs"] == {"count": 1, "of": 1, "longest": 51}
    assert found["accuracy"]["ending_in_summary"] == share(0.0, 0, 1)
    assert found["deviation"]["empty_routing"] == share(0.0769, 1, 13)


def test_an_agent_run_on_an_unapproved_retried_plan_is_counted(path):
    assert of(path, "unapproved")["accuracy"]["ran_without_approval"] == 1
    assert of(path, "clean", "repeat", "code")["accuracy"]["ran_without_approval"] == 0


def test_a_long_plan_that_keeps_finishing_steps_is_not_a_stalled_run():
    done = [step(i, "lead_finder", "Find", "completed") for i in range(1, 40)]
    turns = [m for i in range(1, 40) for m in (aligner(), router(assign(i, "lead_finder", "Find")), result, plan(*done[:i]))]
    assert metrics.longest_stall({"messages": [request, plan(), approval, *turns, wrap_up]}) == 4


def test_the_brief_code_hands_over_counts_as_the_planners_own_words():
    wordy = {**step(1, "lead_finder", "[ ] Find leads"), "details": "20 in Austin"}
    by_code = [request, plan(wordy), approval, aligner(), router(assign(1, "lead_finder", "Find leads\n\nDetails: 20 in Austin")), result, wrap_up]
    assert metrics.identical_task_text([{"messages": by_code}]) == share(1.0, 1, 1)


def test_router_text_and_agent_are_compared_with_the_plan_step(path):
    assert of(path, "clean")["deviation"]["identical_task_text"] == share(0.5, 1, 2)
    assert of(path, "clean")["deviation"]["different_agent"] == share(0.0, 0, 2)
    assert of(path, "unapproved")["deviation"]["different_agent"] == share(1.0, 1, 1)


def test_the_approved_plan_is_compared_with_the_agents_that_ran(path):
    deviation = of(path)["deviation"]
    assert deviation["plan_match"] == share(1.0, 2, 2)  # the clean run and the code run
    assert deviation["plan_changed_after_approval"] == share(0.5, 1, 2)


def test_messages_decided_by_code_are_not_model_turns(path):
    assert of(path, "code")["performance"]["turns_per_agent_run"] == {"ratio": 3.0, "turns": 3, "agent_runs": 1}
    assert of(path, "code")["performance"]["handoff_seconds"] == {"median_s": None, "samples": 0}


def test_end_reasons_are_counted_only_when_recorded(path):
    db = metrics.connect(path)
    found = metrics.runs(db)
    assert metrics.end_reasons(found) is None
    assert metrics.end_reasons(found, {"clean": ["summary"], "repeat": ["guard"]}) == {**share(0.5, 2, 4), "reasons": {"summary": 1, "guard": 1}}
    assert metrics.stored_end_reasons(db) == {"code": ["summary"]}  # the run_end record the loop stores beside its messages
    assert of(path, "code")["accuracy"]["end_reasons"] == {**share(1.0, 1, 1), "reasons": {"summary": 1}}
    assert of(path, "clean")["accuracy"]["end_reasons"] is None


def record(label, task_id, tier, repeat, chat_id, seconds, passed, answer="", **extra):
    return json.dumps(RunRecord(label, task_id, tier, "product", repeat, chat_id, "", "", seconds, answer=answer, passed=passed, **extra).to_json())


def test_the_report_has_the_tier_table_the_agreement_and_the_changed_tasks(path, tmp_path):
    before = [
        record("before", "E1", "easy", 1, "clean", 10, True, "42"),
        record("before", "E1", "easy", 2, "code", 30, True, "42 "),
        record("before", "H1", "hard", 1, "repeat", 100, True, "a", timed_out=True),
        record("before", "H1", "hard", 2, "unapproved", 200, False, "b"),
    ]
    after = [record("after", "E1", "easy", 1, "clean", 8, True, "42"), record("after", "H1", "hard", 1, "clean", 50, True, "a")]
    (tmp_path / "a.jsonl").write_text("\n".join(before) + "\n")
    (tmp_path / "b.jsonl").write_text("\n".join(after) + "\n")
    out = tmp_path / "report.md"
    report.main(["--db", path, "--results", str(tmp_path / "a.jsonl"), str(tmp_path / "b.jsonl"), "--out", str(out)])
    text = out.read_text()
    assert "| easy | 1 of 1 | 100% (2 of 2) | 0 / 0 | 20.0 (10.0 to 30.0) | 4 | 67% (2 of 3) | 100% (2 of 2) |" in text
    assert "| hard | 0 of 1 | 0% (0 of 2) | 1 / 0 | 150.0 (100.0 to 200.0) |" in text
    assert "| complex | not measured | not measured | not measured | not measured | not measured | not measured | not measured |" in text
    assert "| before | easy | 0% (0 of 1) | 100% (1 of 1) |" in text  # two agents, then one; the same answer
    assert "| before | hard | 0% (0 of 1) | 0% (0 of 1) |" in text
    assert "| after | easy | not measured | not measured |" in text
    assert "| H1 | hard | failed | repeat, unapproved | passed | clean |" in text
    assert "| E1 | easy |" not in text

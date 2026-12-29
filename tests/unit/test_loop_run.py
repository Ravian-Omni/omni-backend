"""Whole runs of the real task loop with scripted model replies: no model is called, everything else (the group chat,
the code that picks who speaks, the stored history) is what a real run uses."""

import asyncio
import itertools
import json

import autogen
import pytest

from src.database import get_chat_repository
from src.omni import loop, manager
from src.omni.manager import Omni
from tests.unit.test_leads import temp_db  # noqa: F401 - the temp_db fixture

CHAT, USER = "loop-run", "nobody"
TASK = "Find 10 dentists in Austin"
START = ["chat_manager", "judge_question", "clarifier", "planner_agent", "get_user_acceptance"]
STEP = ["agent_aligner", "agent_router", "agent_caller", "agent_executor", "planner_agent"]


def plan(status: str, overall: str) -> str:
    step = {"task_id": 1, "task": f"[ ] {TASK}", "capability": "lead_finder", "status": status, "details": "Austin, TX; 10 rows",
            "estimated_time": "5 minutes", "parallel": False}
    return json.dumps({"user_request": TASK, "breakdown": [step], "overall_strategy": "One list.", "overall_status": overall})


def scripted(agent, replies) -> None:
    """The agent answers with these texts in turn instead of calling its model."""
    said = iter(replies)
    agent.register_reply([autogen.Agent, None], lambda recipient, messages=None, sender=None, config=None: (True, next(said)), position=0)


@pytest.fixture
def run(temp_db, monkeypatch):  # noqa: F811
    """Runs one task through a real Omni: `plans` are the planner's replies, `result` is what the agent reports each time."""
    model = {"model": "gpt-4.1-mini", "api_key": "sk-test"}
    monkeypatch.setattr(manager.LLMConfigManager, "get_config", lambda name: {"config_list": [dict(model)]})

    async def go(plans, result):
        now = "2026-12-29T10:00:00"
        await (await get_chat_repository()).create_chat(
            {"user_id": USER, "chat_id": CHAT, "messages": [], "raw_messages": [], "created_at": now, "updated_at": now}, "omni")
        omni, briefs, writes, in_turn = Omni(chat_id=CHAT, user_id=USER), [], [], asyncio.Lock()

        async def one_at_a_time(awaitable):
            async with in_turn:
                return await awaitable

        # The app keeps each message through a nested event loop that exists only once the server has started; here the
        # same writes are queued in order and awaited after the run.
        monkeypatch.setattr(manager, "async_to_sync", lambda awaitable: writes.append(asyncio.ensure_future(one_at_a_time(awaitable))))

        async def agent(name, query):
            briefs.append((name, query))
            return result

        async def answer(prompt, **kwargs):  # the person: yes to the plan, skip on a card
            return {"action": "skip"} if kwargs.get("input_type") == "decision_card" else "yes"

        monkeypatch.setattr(omni, "run_persona_capability", agent)
        for proxy in (omni.user_input, omni.get_user_acceptance, omni.user_form, omni):
            proxy.set_input_function(answer)
        scripted(omni.judge_question, [json.dumps({"classification": "task_oriented"})])
        scripted(omni.clarifier, [json.dumps({"needs_input": False, "intro": "", "questions": [], "assumptions": []})])
        scripted(omni.planner, plans)
        scripted(omni.process_completion, ["Summary of the run."])
        omni.set_task_id("task-1")
        await omni.manager.a_initiate_chat(omni.manager, message=str({"task": TASK, "files": []}), clear_history=False)
        await asyncio.gather(*writes)
        stored = await (await get_chat_repository()).get_chat(USER, CHAT, "omni")
        return omni.groupchat.messages, briefs, [m["name"] for m in stored["messages"]]

    return lambda plans, result: asyncio.run(go(plans, result))


def test_a_task_runs_from_the_request_to_the_summary_with_one_model_call_per_step(run):
    messages, briefs, stored = run([plan("pending", "pending"), plan("completed", "completed")], "Saved lead_list-ab12cd34 with 10 rows.")
    assert [m["name"] for m in messages] == [*START, *STEP, "process_completion_agent"]
    aligned, routed = json.loads(messages[5]["content"]), json.loads(messages[6]["content"])
    assert (aligned["final_answer"], aligned["reason"], aligned["decided_by"]) == ("agent_router", "next_step", "code")
    assert routed["decided_by"] == "code" and routed["task_assignments"][0]["capability"] == "lead_finder"
    assert briefs == [("lead_finder", f"{TASK}\n\nDetails: Austin, TX; 10 rows")]  # the planner's words, not a rewrite
    assert loop.end_reason(messages) == "summary"
    assert stored == [n for n in [*START, *STEP, "process_completion_agent"] if n != "agent_caller"]  # a tool call has no text to keep


def test_a_step_that_never_finishes_is_put_to_the_person_after_three_tries_and_then_ends(run):
    """The shape of the worst run in history (one agent given the same step 45 times)."""
    messages, briefs, _ = run(itertools.repeat(plan("pending", "pending")), "Error 503: the service is not available.")
    assert [m["name"] for m in messages] == [*START, *STEP * loop.MAX_STEP_TRIES, "agent_aligner", "manual_verification", "user_form",
                                             "process_completion_agent"]
    assert len(briefs) == loop.MAX_STEP_TRIES
    card = json.loads(messages[-3]["content"])  # written by code: the verification model was not called
    assert card["guard"] == "step_repeat" and [o["value"] for o in card["questions"][0]["options"]] == ["retry", "skip", "stop"]
    assert loop.end_reason(messages) == "guard_declined"

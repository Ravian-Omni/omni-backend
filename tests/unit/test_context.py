import asyncio
import copy
from types import SimpleNamespace

import autogen

from src.omni import context


def m(name, content, **extra):
    return {"role": "user", "name": name, "content": content, **extra}


CALL = {"role": "assistant", "content": None, "tool_calls": [{"id": "call_1", "type": "function", "function": {"name": "lead_finder", "arguments": "{}"}}]}
RESULT = {"role": "tool", "content": "lead_list-ab12cd34, 20 rows", "name": "agent_executor",
          "tool_responses": [{"tool_call_id": "call_1", "role": "tool", "content": "lead_list-ab12cd34, 20 rows"}]}
PAST = [m("chat_manager", "earlier"), m("planner_agent", "old plan 1"), m("planner_agent", "old plan 2"), m("agent_router", "old route"),
        m("process_completion_agent", "Done.")]
RUN = [m("chat_manager", "find dentists and their owners"), m("planner_agent", "plan 1"), m("get_user_acceptance", "yes"),
       m("agent_aligner", "align 1"), m("agent_router", "route 1"), CALL, RESULT, m("planner_agent", "plan 2"),
       m("agent_aligner", "align 2"), m("agent_router", "route 2"), CALL, RESULT, m("planner_agent", "plan 3")]


def test_only_the_latest_plan_aligner_and_router_message_of_the_current_run_is_kept():
    assert context.trim(RUN) == [RUN[0], RUN[2], CALL, RESULT, RUN[8], RUN[9], CALL, RESULT, RUN[12]]


def test_earlier_runs_are_left_alone():
    assert context.trim(PAST + RUN) == PAST + context.trim(RUN)
    assert context.trim(PAST) == PAST


def test_tool_calls_and_their_results_are_never_dropped_or_moved():
    named = [{**CALL, "name": "agent_router"}, {"role": "tool", "name": "agent_router", "tool_call_id": "call_1", "content": "ok"},
             {"role": "function", "name": "planner_agent", "content": "ok"}]
    messages = named + [m("agent_router", "route"), m("planner_agent", "plan")]
    assert context.trim(messages) == messages
    assert [x for x in context.trim(RUN) if x in (CALL, RESULT)] == [CALL, RESULT, CALL, RESULT]


def test_a_run_with_one_step_is_returned_whole():
    one_step = RUN[:7]
    assert context.trim(one_step) == one_step and context.trim([]) == []


def test_the_messages_given_are_not_changed():
    messages = copy.deepcopy(PAST + RUN)
    context.trim(messages)
    assert messages == PAST + RUN


def reply_after_two_plans():
    """A planner that has planned twice: what its reply function is given, and what it has stored."""
    stages = {stage: autogen.ConversableAgent(stage, llm_config=False, human_input_mode="NEVER") for stage in context.STAGES}
    planner = stages["planner"] = autogen.ConversableAgent("planner_agent", llm_config=False, human_input_mode="NEVER")
    group = autogen.ConversableAgent("chat_manager", llm_config=False, human_input_mode="NEVER")
    seen = []
    planner.register_reply([autogen.Agent, None], lambda agent, messages=None, sender=None, config=None: (seen.extend(messages) or True, "ok"), position=0)
    context.install(SimpleNamespace(**stages))

    group.send(m("chat_manager", "find dentists"), planner, request_reply=False, silent=True)
    planner.send("plan 1", group, request_reply=False, silent=True)  # its own messages are stored under its name
    group.send(m("agent_executor", "20 rows"), planner, request_reply=False, silent=True)
    planner.send("plan 2", group, request_reply=False, silent=True)
    asyncio.run(planner.a_generate_reply(sender=group))
    return [x["content"] for x in seen], [x["content"] for x in planner.chat_messages[group]]


def test_the_model_is_sent_the_trimmed_messages_and_the_stored_ones_are_unchanged():
    sent, stored = reply_after_two_plans()
    assert sent == ["find dentists", "20 rows", "plan 2"]
    assert stored == ["find dentists", "plan 1", "20 rows", "plan 2"]


def test_a_failing_trim_sends_the_messages_as_they_are(monkeypatch):
    def broken(messages):
        raise ValueError("boom")

    monkeypatch.setattr(context, "trim", broken)
    sent, stored = reply_after_two_plans()
    assert sent == stored == ["find dentists", "plan 1", "20 rows", "plan 2"]

"""manager.py hands the task loop's decisions to src/omni/loop.py: the aligner, the router and the guard card are code."""

import asyncio
import json
from types import SimpleNamespace

import autogen
import pytest

from src.omni import loop, manager
from src.omni.manager import Omni
from src.omni.memory import LEDGER


def m(name, content):
    return {"role": "user", "name": name, "content": content}


PLAN = m("planner_agent", json.dumps({"breakdown": [{"task_id": 1, "task": "find", "capability": "custom_scout", "status": "pending", "details": ""}],
                                       "overall_status": "pending"}))
REQUEST = m("chat_manager", str({"task": "find buyers", "files": []}))


def omni(messages, *tools):
    """An Omni with only what the code replies read: its chat's messages and the caller's registered functions."""
    me = Omni.__new__(Omni)
    me.chat_id, me.cancellation_token = "chat", None
    me.groupchat = SimpleNamespace(messages=messages)
    me.agent_caller = SimpleNamespace(llm_config={"tools": [{"function": {"name": n}} for n in tools]} if tools else {})
    me.groupchat_config = SimpleNamespace(get_agent_config=lambda name: SimpleNamespace(llm_config="default"))
    return me


def reply(agent):
    sender = autogen.ConversableAgent("manager", llm_config=False, human_input_mode="NEVER")
    return asyncio.run(agent.a_generate_reply(messages=[{"role": "user", "content": "x"}], sender=sender))


def test_the_aligner_answers_from_the_plan_with_the_callers_registered_names():
    messages = [REQUEST, PLAN]
    me = omni(messages, "lead_finder")
    aligner = me.get_agent_aligner()
    assert aligner.llm_config is False
    assert json.loads(reply(aligner)) == loop.align(messages, {"lead_finder"})
    assert json.loads(reply(aligner))["reason"] == "unknown_agent"
    me.agent_caller.llm_config["tools"].append({"function": {"name": "custom_scout"}})  # registered after the aligner was built
    assert json.loads(reply(aligner))["final_answer"] == "agent_router"


def test_the_router_answers_with_the_plans_next_steps():
    messages = [REQUEST, PLAN]
    router = omni(messages).get_agent_router()
    assert router.llm_config is False and json.loads(reply(router)) == loop.route(messages)


def test_the_guard_card_replaces_the_verification_model_only_when_the_aligner_asked_for_it():
    messages = [REQUEST, PLAN] + [m("agent_executor", "done")] * loop.MAX_AGENT_RUNS
    me = omni(messages)
    assert me._show_guard_card(None) == (False, None)  # the model answers as before
    messages.append(m("agent_aligner", json.dumps(loop.align(messages))))
    final, form = me._show_guard_card(None)
    assert final and json.loads(form) == loop.guard_form(messages) and json.loads(form)["guard"] == "budget"


def test_the_verifier_has_the_guard_card_ahead_of_its_model(monkeypatch):
    model = {"config_list": [{"model": "gpt-4.1-mini", "api_key": "sk-test"}]}
    monkeypatch.setattr(manager.LLMConfigManager, "get_config", lambda name: dict(model))
    me = omni([REQUEST, PLAN] + [m("agent_executor", "done")] * loop.MAX_AGENT_RUNS)
    me.groupchat.messages.append(m("agent_aligner", json.dumps(loop.align(me.groupchat.messages))))
    assert json.loads(reply(me.get_manual_verification()))["guard"] == "budget"  # no model is reached


def test_code_replies_are_stored_in_the_group_chat_under_the_agents_name():
    me = omni([])
    aligner, router = me.get_agent_aligner(), me.get_agent_router()
    user = autogen.ConversableAgent("chat_manager", llm_config=False, human_input_mode="NEVER")

    def pick(last, chat):
        return {"chat_manager": aligner, "agent_aligner": router}.get(last.name)

    me.groupchat = autogen.GroupChat(agents=[user, aligner, router], messages=[PLAN.copy()], speaker_selection_method=pick, max_round=5)
    boss = autogen.GroupChatManager(groupchat=me.groupchat, llm_config=False)
    asyncio.run(user.a_initiate_chat(boss, message="go", clear_history=False, silent=True))
    said = {s["name"]: json.loads(s["content"]) for s in me.groupchat.messages[2:]}
    assert said["agent_aligner"]["final_answer"] == "agent_router"
    assert said["agent_router"]["task_assignments"][0]["task"] == "find"


def test_the_next_speaker_is_given_the_note_before_it_speaks():
    sent = []
    me = omni([])
    me.manager = SimpleNamespace(send=lambda msg, to, **kw: sent.append((msg, to.name, kw)))
    claim = m("planner_agent", json.dumps({"breakdown": [{"task_id": 1, "status": "pending"}], "overall_status": "completed"}))
    chat = SimpleNamespace(messages=[REQUEST, claim], agent_by_name=lambda n: SimpleNamespace(name=n))
    assert me.custom_speaker_selection_func(SimpleNamespace(name="planner_agent"), chat).name == "planner_agent"
    note = {"role": "user", "name": LEDGER, "content": loop.SETTLE_NOTE}
    assert chat.messages[-1] == note and sent == [(note, "planner_agent", {"request_reply": False, "silent": True})]


def test_a_run_with_no_next_speaker_ends_and_a_cancelled_one_raises():
    me = omni([])
    chat = SimpleNamespace(messages=[REQUEST, m("conversation_agent", "hi")])
    assert me.custom_speaker_selection_func(SimpleNamespace(name="conversation_agent"), chat) is None
    me.cancellation_token = SimpleNamespace(is_cancelled=lambda: True)
    with pytest.raises(asyncio.CancelledError):
        me.custom_speaker_selection_func(SimpleNamespace(name="conversation_agent"), chat)


def test_the_names_other_code_uses_still_come_from_the_manager():
    assert (manager.EMPTY_PLAN_NOTE, manager.MAX_SAME_PLAN_ANSWERS, manager.SKIPPED) == (loop.EMPTY_PLAN_NOTE, 3, loop.SKIPPED)
    for name in ("is_approval", "same_plan_answer", "skipped_verification", "request_text", "assigned", "direct_calls",
                 "caller_stopped_mid_plan", "has_pending_plan"):
        assert getattr(Omni, f"_{name}") is getattr(loop, name), name
    assert Omni._is_approval("yes, looks good.") and not Omni._is_approval("no")
    assert Omni._has_pending_plan([PLAN, m("get_user_acceptance", "yes")])


def test_a_built_omni_has_code_for_its_aligner_and_router_and_trims_its_models(monkeypatch):
    model = {"config_list": [{"model": "gpt-4.1-mini", "api_key": "sk-test"}]}
    monkeypatch.setattr(manager.LLMConfigManager, "get_config", lambda name: {**model, "config_list": [dict(model["config_list"][0])]})
    built = Omni(chat_id="loop-wiring", user_id="nobody")
    assert built.agent_aligner.llm_config is False and built.agent_router.llm_config is False
    assert built.planner.hook_lists["process_all_messages_before_reply"] and not built.agent_aligner.hook_lists["process_all_messages_before_reply"]
    built.groupchat.messages.extend([REQUEST, PLAN])
    assert json.loads(reply(built.agent_aligner))["reason"] == "unknown_agent"  # custom_scout is not registered on the caller
    assert json.loads(reply(built.agent_router)) == loop.route(built.groupchat.messages)
    assert asyncio.run(built.refresh_user_context()) is True
    monkeypatch.setattr(manager.orchestrator, "user_cards", lambda *a: (_ for _ in ()).throw(RuntimeError("down")))
    assert asyncio.run(built.refresh_user_context()) is False

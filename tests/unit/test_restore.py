"""A resumed chat holds every stored message, the last one too, and each task starts from the chat as stored."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from autogen import ConversableAgent, GroupChat, GroupChatManager

from src.database import get_chat_repository
from src.managers.connection import WebSocketManager
from src.omni.memory import LEDGER, compact, restore, restore_stored
from tests.unit.test_leads import temp_db  # noqa: F401 - the temp_db fixture

NAMES = ["planner_agent", "agent_executor", "process_completion_agent", "get_user_acceptance"]


def m(name, content):
    return {"role": "user", "name": name, "content": content}


DONE = [m("chat_manager", "find 20 dentists"), m("planner_agent", "{plan}"), m("agent_executor", "out"),
        m("process_completion_agent", "Saved lead_list-abc (20 rows).")]
APPROVED = DONE + [m("chat_manager", "now email them"), m("planner_agent", "{plan 2}"), m("get_user_acceptance", "yes")]


def group():
    chat = GroupChat(agents=[ConversableAgent(n, llm_config=False) for n in NAMES], messages=[])
    return GroupChatManager(chat, name="chat_manager", llm_config=False)


def held(manager):
    """What the group chat holds, then what each agent holds."""
    chat = manager.groupchat
    return [[x["content"] for x in chat.messages]] + [[x["content"] for x in a.chat_messages[manager]] for a in chat.agents]


def all_of(messages):
    return [[x["content"] for x in messages]] * (len(NAMES) + 1)


@pytest.mark.parametrize("history, ledger, last", [
    (DONE, "Files saved in this chat: lead_list-abc", "Files saved in this chat: lead_list-abc"),
    (DONE, "", "Saved lead_list-abc (20 rows)."),
    (APPROVED, "Files saved in this chat: lead_list-abc", "yes"),
], ids=["a finished chat with saved files", "a finished chat without files", "a chat cut just after plan approval"])
def test_after_a_restore_the_group_chat_and_every_agent_hold_every_message(history, ledger, last):
    manager, given = group(), compact(history, ledger)
    restore(manager, given)
    assert held(manager) == all_of(given)
    assert manager.groupchat.messages[-1]["content"] == last
    assert (LEDGER in [x["name"] for x in manager.groupchat.messages]) == bool(ledger)


def omni():
    return SimpleNamespace(user_id="u", manager=group())


async def store(messages):
    await (await get_chat_repository()).create_chat({"user_id": "u", "chat_id": "c1", "messages": messages}, "omni")


def test_a_task_starts_from_the_stored_history_when_the_instance_holds_an_older_copy(temp_db):
    instance = omni()
    restore(instance.manager, DONE[:1])  # as loaded before another instance finished the run

    async def scenario():
        await store(APPROVED)
        await restore_stored(instance, "c1")

    asyncio.run(scenario())
    assert held(instance.manager) == all_of(compact(APPROVED))


def test_a_chat_with_no_stored_messages_is_left_alone(temp_db):
    instance = omni()
    restore(instance.manager, DONE)

    async def scenario():
        await restore_stored(instance, "c1")  # no such chat
        await store([])
        await restore_stored(instance, "c1")

    asyncio.run(scenario())
    assert held(instance.manager) == all_of(DONE)


def test_a_task_made_of_leftover_notes_starts_from_the_stored_history_too(temp_db, monkeypatch):
    monkeypatch.setattr(WebSocketManager, "_retitle", AsyncMock())  # no model call
    pages = WebSocketManager()
    instance = omni()
    instance.groupchat = instance.manager.groupchat
    instance.refresh_user_context, instance._set_cancellation_token, instance.set_task_id = AsyncMock(), MagicMock(), MagicMock()
    seen = []

    async def run(*args, **kwargs):
        seen.append(held(instance.manager))
        if len(seen) == 1:  # the first run stores its messages, and a note arrives too late for its agents
            await (await get_chat_repository()).append_message("c1", {}, m("process_completion_agent", "first run done"), "omni")
            pages.add_note("c1", "also call them")

    instance.manager.refuse, instance.manager.a_initiate_chat = AsyncMock(), run

    async def scenario():
        await store(DONE)
        await pages.connect(SimpleNamespace(accept=AsyncMock(), send_json=AsyncMock()), "c1")
        await pages.start_chat_stream("c1", {"type": "start", "task": "find more", "files": []}, instance)
        while len(seen) < 2 or pages.is_running("c1"):
            await asyncio.sleep(0.01)

    asyncio.run(asyncio.wait_for(scenario(), 10))
    assert seen == [all_of(compact(DONE)), all_of(compact(DONE + [m("process_completion_agent", "first run done")]))]

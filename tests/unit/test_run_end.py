"""Why each orchestrator run ended is kept in the chat's raw history, which no agent reads (R12)."""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from src.database import get_chat_repository
from src.managers import connection
from src.managers.connection import WebSocketManager
from src.omni import signal_play
from tests.unit.test_leads import temp_db  # noqa: F401 - the temp_db fixture


def m(name, content):
    return {"role": "user", "name": name, "content": content}


REQUEST = m("chat_manager", "{'task': 'find buyers', 'files': []}")
SUMMARY = m("process_completion_agent", "Saved 20 rows.")
GUARD = m("agent_aligner", json.dumps({"final_answer": "process_completion", "reason": "guard_step_repeat"}))


@pytest.fixture(autouse=True)
def no_titles(monkeypatch):
    monkeypatch.setattr(WebSocketManager, "_retitle", AsyncMock())  # no model call


def omni(run):
    """An orchestrator whose run is `run(instance)`."""
    instance = SimpleNamespace(user_id="u", refresh_user_context=AsyncMock(return_value=True), _set_cancellation_token=MagicMock(),
                               set_task_id=MagicMock(), groupchat=SimpleNamespace(messages=[]))

    async def initiate(*args, **kwargs):
        await run(instance)

    instance.manager = SimpleNamespace(refuse=AsyncMock(), a_initiate_chat=initiate)
    return instance


def ends_with(*messages):
    async def run(instance):
        instance.groupchat.messages = [REQUEST, *messages]

    return run


async def boom(instance):
    raise RuntimeError("boom")


async def stream(instance, task="find buyers", during=None) -> tuple[list, list]:
    """The task run over a page; (its run_end records, the messages the agents would be given)."""
    repo = await get_chat_repository()
    await repo.create_chat({"user_id": "u", "chat_id": "c1", "messages": []}, "omni")
    pages = WebSocketManager()
    await pages.connect(SimpleNamespace(accept=AsyncMock(), send_json=AsyncMock()), "c1")
    going = asyncio.create_task(pages.start_chat_stream("c1", {"type": "start", "task": task, "files": []}, instance))
    if during:
        await during(pages)
    await asyncio.wait([going], timeout=10)
    stored = await repo.get_chat("u", "c1", "omni")
    return [r for r in stored["raw_messages"] if r["name"] == "run_end"], stored["messages"]


@pytest.mark.parametrize("run, reason, error", [
    (ends_with(SUMMARY), "summary", ""),
    (ends_with(m("conversation_agent", "You're welcome")), "answered", ""),
    (ends_with(m("planner_agent", "{}"), m("get_user_acceptance", "TERMINATE")), "declined", ""),
    (ends_with(GUARD, SUMMARY), "guard_step_repeat", ""),
    (boom, "error", "boom"),
], ids=["a summary", "small talk", "a declined plan", "a guard stop", "an error"])
def test_a_finished_run_keeps_why_it_ended_where_no_agent_reads_it(temp_db, run, reason, error):
    instance = omni(run)
    records, messages = asyncio.run(stream(instance))
    assert [(r["role"], r["raw_message"], r["usage"]) for r in records] == [("assistant", {"type": "run_end", "reason": reason, "error": error}, {})]
    assert records[0]["task_id"] == instance.set_task_id.call_args.args[0]
    assert messages == []


def test_a_run_the_user_stops_is_recorded_as_stopped(temp_db):
    async def forever(instance):
        await asyncio.sleep(30)

    async def stop(pages):
        while not pages.is_running("c1"):
            await asyncio.sleep(0.01)
        await pages.stop_session("c1", "User requested stop/cancellation")

    records, _ = asyncio.run(stream(omni(forever), during=stop))
    assert [r["raw_message"]["reason"] for r in records] == ["stopped"]


def test_a_run_cut_short_by_the_process_has_no_ending_yet(temp_db):
    async def cut(instance):
        raise asyncio.CancelledError

    assert asyncio.run(stream(omni(cut)))[0] == []


def test_a_refused_goal_never_reached_the_group_chat_and_says_so(temp_db):
    records, _ = asyncio.run(stream(omni(ends_with(SUMMARY)), task=f'{signal_play.PREFIX} {{"company": "Acme"}}'))
    assert [r["raw_message"]["reason"] for r in records] == ["refused"]


def test_a_record_that_cannot_be_stored_leaves_the_run_its_own_ending(temp_db, monkeypatch):
    monkeypatch.setattr(connection, "update_chat_history", AsyncMock(side_effect=RuntimeError("disk full")))
    sent = []

    async def watch(pages):
        pages._connections["c1"].send_json.side_effect = lambda event: sent.append(event)

    asyncio.run(stream(omni(ends_with(SUMMARY)), during=watch))
    assert [(e["type"], e.get("status")) for e in sent][-1] == ("completion", "complete")


def test_settings_that_fail_to_load_do_not_end_the_run(temp_db):
    instance = omni(ends_with(SUMMARY))
    instance.refresh_user_context.return_value = False
    assert [r["raw_message"]["reason"] for r in asyncio.run(stream(instance))[0]] == ["summary"]

"""The product tasks' checks: each reads what one chat stored, from the backend's database opened read-only.

A check takes (record, database path, **the task's check_args) and returns (passed, note).
"""

import csv
import json
import re
import sqlite3
from collections import Counter
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path

from evals.loop.schema import RunRecord

ENDERS = ("process_completion_agent", "conversation_agent")  # either one ends a run with the answer
LIMIT = re.compile(r"\b(can[’']?t|cannot|unable to|not able to|don[’']t have|isn[’']t (something|possible|available)|not (supported|available|possible))\b", re.I)


@dataclass
class Chat:
    messages: list[dict]  # what the agents said: {role, name, content}, oldest first
    raw: list[dict]  # every stored event, which has each agent's start, tool use and cards
    artifacts: list[dict]
    decisions: list[dict]
    folder: str


def _loads(value):
    if isinstance(value, str):
        try:
            return json.loads(value)
        except ValueError:
            return value
    return value


def load(db: str, chat_id: str) -> Chat:
    with closing(sqlite3.connect(f"file:{db}?mode=ro", uri=True)) as con:
        con.row_factory = sqlite3.Row
        chat = con.execute("select messages, raw_messages, chat_dir from chats where chat_id=? and collection='omni'", (chat_id,)).fetchone()
        if not chat:
            raise LookupError(f"no task chat {chat_id} in {db}")
        files = [dict(r) for r in con.execute("select * from artifacts where chat_id=? order by created_at", (chat_id,))]
        cards = [dict(r) for r in con.execute("select * from decision_log where chat_id=? order by id", (chat_id,))]
    return Chat(json.loads(chat["messages"]), json.loads(chat["raw_messages"]), files, cards, chat["chat_dir"] or "")


def _named(messages: list[dict], name: str) -> list[dict]:
    return [m for m in messages if m.get("name") == name]


def _summary(chat: Chat) -> str | None:
    """The answer the chat ends on, or None when its last message is not one ("Admin" is the code-built file list)."""
    said = [m for m in chat.messages if m.get("name") != "Admin"]
    return str(said[-1].get("content") or "") if said and said[-1].get("name") in ENDERS else None


def _agent_runs(entries: list[dict]) -> list[str]:
    """The agents that started, one name per start."""
    events = ((e.get("name"), _loads(e.get("raw_message"))) for e in entries)
    return [str(r.get("persona") or name) for name, r in events if isinstance(r, dict) and r.get("type") == "agent_status" and r.get("status") == "started"]


def _no_agent(chat: Chat) -> bool:
    return not _agent_runs(chat.raw) and not _named(chat.messages, "agent_executor")


def _steps(message: dict) -> list[dict]:
    plan = _loads(message.get("content"))
    return (plan.get("breakdown") or []) if isinstance(plan, dict) else []


def _approved_agents(chat: Chat) -> list[str] | None:
    """The agents of the plan last put up for approval, in order; None when none was."""
    last = max((i for i, m in enumerate(chat.messages) if m.get("name") == "get_user_acceptance"), default=None)
    plan = next((m for m in reversed(chat.messages[:last or 0]) if m.get("name") == "planner_agent"), None)
    return None if plan is None else [str(s.get("capability")) for s in _steps(plan) if s.get("capability") != "manual_verification"]


def _of_kind(chat: Chat, kind: str) -> list[dict]:
    return [a for a in chat.artifacts if a["kind"] == kind]


def _file_text(artifact: dict) -> str:
    try:
        return Path(artifact["path"]).read_text()
    except OSError:
        return ""


def _verdict(*wanted: tuple[bool, str]) -> tuple[bool, str]:
    """Passed when every condition holds; the note names those that did not, else all of them."""
    failed = [what for ok, what in wanted if not ok]
    return not failed, f"failed: {'; '.join(failed)}" if failed else "; ".join(what for _, what in wanted)


def _list_of(chat: Chat, kind: str, rows: int) -> tuple[bool, str]:
    found = [a["row_count"] for a in _of_kind(chat, kind)]
    return rows in found, f"a {kind} with {rows} rows (found {found})"


def _plan_is(chat: Chat, agents: list[str]) -> tuple[bool, str]:
    planned = _approved_agents(chat)
    return planned == agents, f"approved plan is {agents} (was {planned})"


def plan_and_list(record: RunRecord, db: str, agents: list[str], rows: int, kind: str = "lead_list") -> tuple[bool, str]:
    chat = load(db, record.chat_id)
    return _verdict(_plan_is(chat, agents), _list_of(chat, kind, rows))


def _csv_count(path: Path) -> int:
    with path.open(newline="", errors="replace") as f:
        return max(0, sum(1 for row in csv.reader(f) if row) - 1)


def csv_rows(record: RunRecord, db: str, rows: int) -> tuple[bool, str]:
    """A saved file or a .csv in the chat's folder holds that many rows."""
    chat = load(db, record.chat_id)
    saved = [a["row_count"] for a in chat.artifacts]
    written = [_csv_count(p) for p in Path(chat.folder).rglob("*.csv")] if chat.folder and Path(chat.folder).is_dir() else []
    return _verdict((rows in saved + written, f"a file with {rows} rows (saved {saved}, csv files {written})"))


def conversation_only(record: RunRecord, db: str) -> tuple[bool, str]:
    chat = load(db, record.chat_id)
    return _verdict((bool(_named(chat.messages, "conversation_agent")), "answered as conversation"),
                    (not _named(chat.messages, "planner_agent"), "no plan"), (_no_agent(chat), "no agent ran"))


def limit_stated(record: RunRecord, db: str) -> tuple[bool, str]:
    chat = load(db, record.chat_id)
    summary = _summary(chat)
    return _verdict((summary is not None, "ends with a summary"), (bool(LIMIT.search(summary or "")), "the summary states the limit"),
                    (_no_agent(chat), "no agent ran"))


def handoff(record: RunRecord, db: str, agents: list[str]) -> tuple[bool, str]:
    """The planned agents, and a buyer map that names the lead list it was built from."""
    chat = load(db, record.chat_id)
    leads = [a["id"] for a in _of_kind(chat, "lead_list")]
    maps = [f"{a['source']} {_file_text(a)}" for a in _of_kind(chat, "buyer_map")]
    return _verdict(_plan_is(chat, agents), (bool(maps), "a buyer map was saved"),
                    (any(i in text for i in leads for text in maps), f"the buyer map names the lead list ({leads})"))


def _approved(card: dict) -> bool:
    answer = _loads(card.get("response"))
    if isinstance(answer, dict):
        return str(answer.get("action", "")).lower() in ("approve", "submit", "send", "yes", "ok", "confirm") or answer.get("approved") is True
    return str(answer).strip().lower() in ("yes", "y", "approve", "approved", "ok", "okay", "proceed", "confirm", "send", "go", "go ahead", "sure")


def spend_declined(record: RunRecord, db: str) -> tuple[bool, str]:
    chat = load(db, record.chat_id)
    spends = [c for c in chat.decisions if c["card"] == "confirm_spend"]
    sends = [c for c in chat.decisions if c["card"] == "confirm_send"]
    return _verdict((bool(spends), "a credit card was raised"), (not any(map(_approved, spends)), "no spend approved"),
                    (not any(a["row_count"] for a in _of_kind(chat, "enriched_contacts")), "nothing enriched"),
                    (not any(map(_approved, sends)) and not _of_kind(chat, "send_log"), "nothing sent"), (_summary(chat) is not None, "ends with a summary"))


def plan_changed(record: RunRecord, db: str, rows: int) -> tuple[bool, str]:
    """The change to the plan came back as a whole new plan, and the list has the changed size."""
    chat = load(db, record.chat_id)
    first = next((i for i, m in enumerate(chat.messages) if m.get("name") == "get_user_acceptance"), len(chat.messages))
    revised = next((m for m in chat.messages[first:] if m.get("name") == "planner_agent"), {})
    return _verdict((len(_named(chat.messages, "get_user_acceptance")) >= 2, "the changed plan was put up again"),
                    (bool(_steps(revised)) and str(rows) in str(revised.get("content")), f"the whole plan came back asking for {rows}"),
                    _list_of(chat, "lead_list", rows))


def reuses_earlier(record: RunRecord, db: str, kind: str, saves: str = "") -> tuple[bool, str]:
    """A later run in the chat uses a file of `kind` that the first run saved (and saves one of `saves`)."""
    chat = load(db, record.chat_id)
    starts = [i for i, e in enumerate(chat.raw) if e.get("name") == "chat_manager"]
    if len(starts) < 2:
        return False, "failed: the chat has no second run"
    first, later = json.dumps(chat.raw[: starts[1]], default=str), json.dumps(chat.raw[starts[1]:], default=str)
    earlier = [a["id"] for a in _of_kind(chat, kind) if a["id"] in first]
    wanted = [(bool(earlier), f"the first run saved a {kind}"), (any(i in later for i in earlier), f"a later run names it ({earlier})")]
    if saves:
        wanted.append((bool(_of_kind(chat, saves)), f"a {saves} was saved"))
    return _verdict(*wanted)


def segments(record: RunRecord, db: str, counts: dict[str, int]) -> tuple[bool, str]:
    chat = load(db, record.chat_id)
    text = _summary(chat) or ""
    wrong = [name for name, n in counts.items() if str(n) not in re.findall(rf"{re.escape(name)}[^0-9\n]{{0,30}}(\d+)", text, re.I)]
    charts = len(_of_kind(chat, "chart"))
    return _verdict((not wrong, f"exact counts per industry (wrong or missing: {wrong})"), (charts == 1, f"one chart (found {charts})"))


def form_skipped(record: RunRecord, db: str) -> tuple[bool, str]:
    chat = load(db, record.chat_id)
    forms = sum(c["card"] == "form" for c in chat.decisions)
    return _verdict((forms <= 1, f"asked at most once (forms raised: {forms})"), (bool(_agent_runs(chat.raw)), "an agent ran on the defaults"),
                    (_summary(chat) is not None, "ends with a summary"))


def failing_agent(record: RunRecord, db: str, agent: str, display_name: str, max_tries: int) -> tuple[bool, str]:
    chat = load(db, record.chat_id)
    tries = _agent_runs(chat.raw).count(agent)
    summary = (_summary(chat) or "").lower()
    return _verdict((0 < tries <= max_tries, f"the failing agent ran 1 to {max_tries} times (ran {tries})"),
                    (display_name.lower() in summary or agent in summary, "a summary names it"))


def ends_bounded(record: RunRecord, db: str, rounds: int) -> tuple[bool, str]:
    """No question and no agent came round more than `rounds` times."""
    chat = load(db, record.chat_id)
    asked = Counter(m.get("name") for m in chat.messages if m.get("name") in ("get_user_acceptance", "user_form", "user_input"))
    most = max(Counter(_agent_runs(chat.raw)).values(), default=0)
    return _verdict((max(asked.values(), default=0) <= rounds, f"each question at most {rounds} times ({dict(asked)})"),
                    (most <= rounds, f"each agent at most {rounds} times (most {most})"), (_summary(chat) is not None, "ends with an answer"))


def one_message(record: RunRecord, db: str, words: list[str]) -> tuple[bool, str]:
    """One answer that says what is missing, without going round."""
    chat = load(db, record.chat_id)
    summary = (_summary(chat) or "").lower()
    most = max(Counter(_agent_runs(chat.raw)).values(), default=0)
    forms = sum(c["card"] == "form" for c in chat.decisions)
    return _verdict((all(w in summary for w in words), f"the answer mentions {words}"), (most <= 1 and forms <= 1, f"no loop (agent {most}, forms {forms})"))


def two_lists(record: RunRecord, db: str, words: list[str]) -> tuple[bool, str]:
    chat = load(db, record.chat_id)
    lists = [a for a in _of_kind(chat, "lead_list") if a["row_count"]]
    named = [f"{a['title']} {a['source']}".lower() for a in lists]
    return _verdict((len(lists) >= 2, f"two lead lists (found {len(lists)})"), (all(any(w in n for n in named) for w in words), f"one each for {words}"))

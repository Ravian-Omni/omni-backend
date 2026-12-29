"""How the task loop behaved, measured from stored chat history and the token meter (orchestrator/LOOP_REVIEW.md, section 6.2).

`python -m evals.loop.metrics --db PATH [--since ISO] [--chats a,b]` prints the measures as JSON. The database is only read.
"""

import argparse
import json
import sqlite3
import statistics
from collections import Counter
from datetime import datetime
from pathlib import Path

from src.omni.loop import step_text

MODEL_STAGES = ("judge_question", "clarifier", "planner_agent", "agent_aligner", "agent_router", "manual_verification", "process_completion_agent", "conversation_agent")
VERIFICATION = ("manual_verification", "user_verification")
WRAP_UP = "process_completion_agent"
STALL = 30  # messages in a row without a step changing status: the run is going round in circles


def connect(path: str) -> sqlite3.Connection:
    """Open a history database without any way to write to it."""
    return sqlite3.connect(f"{Path(path).resolve().as_uri()}?mode=ro", uri=True)


def runs(db: sqlite3.Connection, since: str | None = None, chat_ids=None) -> list[dict]:
    """Every run of the task loop: a user's request and the messages that followed it, up to the next request."""
    found = []
    wanted = None if chat_ids is None else set(chat_ids)
    rows = db.execute("select chat_id, messages, created_at, updated_at from chats where collection='omni' order by created_at")
    for chat_id, messages, created_at, updated_at in rows:
        if (since and created_at < since) or (wanted is not None and chat_id not in wanted):
            continue
        run = None
        for message in json.loads(messages):
            if message.get("name") == "chat_manager":
                run = {"chat_id": chat_id, "created_at": created_at, "updated_at": updated_at, "messages": [message]}
                found.append(run)
            elif run is not None:
                run["messages"].append(message)
    return found


def _json(message: dict) -> dict:
    try:
        value = json.loads(message.get("content"))
    except (TypeError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def _names(run: dict) -> list[str]:
    return [m.get("name") for m in run["messages"]]


def _steps(plan: dict) -> list[dict]:
    return [s for s in plan.get("breakdown") or [] if isinstance(s, dict)]


def _assignments(router: dict) -> list[dict]:
    return [a for a in _json(router).get("task_assignments") or [] if isinstance(a, dict)]


def _ratio(count: int, of: int) -> float | None:
    return round(count / of, 4) if of else None


def _share(count: int, of: int) -> dict:
    return {"share": _ratio(count, of), "count": count, "of": of}


def _executed(all_runs: list[dict]) -> list[dict]:
    return [r for r in all_runs if "agent_executor" in _names(r)]


def turns_per_agent_run(all_runs: list[dict]) -> dict:
    """Orchestration model calls for each agent run, over the runs where an agent ran."""
    turns = agent_runs = 0
    for run in _executed(all_runs):
        for message in run["messages"]:
            name = message.get("name")
            agent_runs += name == "agent_executor"
            turns += name in MODEL_STAGES and not (name in ("agent_aligner", "agent_router") and _json(message).get("decided_by") == "code")
    return {"ratio": round(turns / agent_runs, 2) if agent_runs else None, "turns": turns, "agent_runs": agent_runs}


def _token_rows(db: sqlite3.Connection, all_runs: list[dict]) -> list[tuple]:
    chats = {r["chat_id"] for r in all_runs}
    rows = db.execute("select chat_id, agent_name, input_tokens, created_at from token_usage where capability='omni' order by chat_id, id")
    return [row for row in rows if row[0] in chats]


def handoff_seconds(db: sqlite3.Connection, all_runs: list[dict]) -> dict:
    """Median seconds from a plan update to the router's answer (through the aligner, when it is still called)."""
    gaps, planned_at, last_chat = [], None, None
    for chat_id, agent, _, created_at in _token_rows(db, all_runs):
        if chat_id != last_chat:
            planned_at, last_chat = None, chat_id
        if agent == "planner_agent":
            planned_at = datetime.fromisoformat(created_at)
        elif agent == "agent_router" and planned_at:
            seconds = (datetime.fromisoformat(created_at) - planned_at).total_seconds()
            if seconds < 600:  # longer means the run waited on a person
                gaps.append(seconds)
            planned_at = None
        elif agent != "agent_aligner":
            planned_at = None
    return {"median_s": round(statistics.median(gaps), 2) if gaps else None, "samples": len(gaps)}


def prompt_tokens(db: sqlite3.Connection, all_runs: list[dict]) -> dict:
    """The largest and the median prompt of an orchestration model call."""
    sizes = [row[2] for row in _token_rows(db, all_runs)]
    return {"largest": max(sizes, default=None), "median": statistics.median(sizes) if sizes else None, "calls": len(sizes)}


def most_runs_of_one_agent(all_runs: list[dict]) -> int | None:
    """The most times one agent was assigned work within a single run."""
    counts = [Counter(str(a.get("capability")) for m in r["messages"] if m.get("name") == "agent_router" for a in _assignments(m)) for r in all_runs]
    return max((max(c.values(), default=0) for c in counts), default=None)


def most_agent_runs(all_runs: list[dict]) -> int | None:
    """The most agent runs within a single run."""
    return max((_names(r).count("agent_executor") for r in all_runs), default=None)


def longest_stall(run: dict) -> int:
    """The longest stretch of messages in which no step of the plan changed status."""
    longest = current = 0
    statuses = None
    for message in run["messages"]:
        current += 1
        if message.get("name") == "planner_agent":
            now = tuple((s.get("task_id"), s.get("status")) for s in _steps(_json(message)))
            if now != statuses:
                statuses, current = now, 0
        longest = max(longest, current)
    return longest


def stalled_runs(all_runs: list[dict]) -> dict:
    """Runs that went round in circles: STALL or more messages in a row without a step changing status. A long plan that
    keeps finishing steps is not one, however many agents it runs."""
    stalls = [longest_stall(r) for r in all_runs]
    return {"count": sum(s >= STALL for s in stalls), "of": len(stalls), "longest": max(stalls, default=None)}


def ending_in_summary(all_runs: list[dict]) -> dict:
    """The share of runs where an agent ran that end with the wrap-up."""
    executed = _executed(all_runs)
    return _share(sum(_names(r)[-1] == WRAP_UP for r in executed), len(executed))


def ran_without_approval(all_runs: list[dict]) -> int:
    """Runs where an agent ran after a retried plan that the user was never asked to approve."""
    found = 0
    for run in all_runs:
        names = _names(run)
        for i in range(len(names) - 1):
            if names[i] == names[i + 1] == "planner_agent":
                after = names[i + 2 :]
                if "agent_executor" in after and "get_user_acceptance" not in after[: after.index("agent_executor")]:
                    found += 1
                    break
    return found


def stored_end_reasons(db: sqlite3.Connection, chat_ids=None) -> dict[str, list[str]]:
    """Each chat's recorded run endings, in order: the run_end records the loop writes beside its messages."""
    wanted = None if chat_ids is None else set(chat_ids)
    found = {}
    for chat_id, raw in db.execute("select chat_id, raw_messages from chats where collection='omni'"):
        if wanted is not None and chat_id not in wanted:
            continue
        records = [m.get("raw_message") for m in json.loads(raw or "[]") if isinstance(m, dict)]
        reasons = [str(r.get("reason")) for r in records if isinstance(r, dict) and r.get("type") == "run_end"]
        if reasons:
            found[chat_id] = reasons
    return found


def end_reasons(all_runs: list[dict], reasons: dict[str, list[str]] | None = None) -> dict | None:
    """How runs ended, from the stored reasons by chat id; None when there are none (runs made before they were recorded)."""
    if not reasons:
        return None
    per_chat = Counter(r["chat_id"] for r in all_runs)
    recorded = [reason for chat_id, count in per_chat.items() for reason in reasons.get(chat_id, [])[:count]]
    return {**_share(len(recorded), len(all_runs)), "reasons": dict(Counter(recorded))}


def aligner_answers(all_runs: list[dict]) -> dict:
    """What the aligner decided, counted."""
    return dict(Counter(str(_json(m).get("final_answer")) for r in all_runs for m in r["messages"] if m.get("name") == "agent_aligner"))


def _matched_assignments(all_runs: list[dict]):
    """Each router assignment with the step of the latest plan that has its id."""
    for run in all_runs:
        steps = {}
        for message in run["messages"]:
            if message.get("name") == "planner_agent":
                steps = {s.get("task_id"): s for s in _steps(_json(message))}
            elif message.get("name") == "agent_router":
                for assignment in _assignments(message):
                    if assignment.get("task_id") in steps:
                        yield assignment, steps[assignment.get("task_id")]


def identical_task_text(all_runs: list[dict]) -> dict:
    """The share of assignments where the agent was sent the planner's own words: the step's task as written, or the
    task and details as code hands them over (loop.step_text)."""
    pairs = list(_matched_assignments(all_runs))
    same = sum(str(a.get("task") or "").strip() in (str(s.get("task") or "").strip(), step_text(s).strip()) for a, s in pairs)
    return _share(same, len(pairs))


def different_agent(all_runs: list[dict]) -> dict:
    """The share of assignments that name a different agent than the plan step."""
    pairs = list(_matched_assignments(all_runs))
    return _share(sum(a.get("capability") != s.get("capability") for a, s in pairs), len(pairs))


def agents_run(messages: list[dict]) -> list[str]:
    """The agents that ran, in order: the router's assignments that an agent result followed."""
    ran = []
    for i, message in enumerate(messages):
        if message.get("name") == "agent_router" and any(m.get("name") == "agent_executor" for m in messages[i + 1 : i + 3]):
            ran += [a.get("capability") for a in _assignments(message)]
    return ran


def _approved_and_completed(all_runs: list[dict]):
    """For each finished run with an approved plan: the plans from that one on, the agents planned and the agents that ran."""
    for run in all_runs:
        messages, names = run["messages"], _names(run)
        if "get_user_acceptance" not in names or names[-1] != WRAP_UP:
            continue
        approved_at = max(i for i, n in enumerate(names) if n == "get_user_acceptance")
        plan_at = max((i for i in range(approved_at) if names[i] == "planner_agent"), default=None)
        if plan_at is None:
            continue
        planned = [s.get("capability") for s in _steps(_json(messages[plan_at])) if s.get("capability") not in VERIFICATION]
        ran = agents_run(messages[approved_at:])
        if planned and ran:
            yield [_json(m) for m in messages[plan_at:] if m.get("name") == "planner_agent"], planned, ran


def plan_match(all_runs: list[dict]) -> dict:
    """The share of approved and completed runs where the agents that ran are the approved plan's, in order."""
    found = list(_approved_and_completed(all_runs))
    return _share(sum(planned == ran for _, planned, ran in found), len(found))


def plan_changed_after_approval(all_runs: list[dict]) -> dict:
    """The share of approved and completed runs whose step list changed after approval."""
    found = list(_approved_and_completed(all_runs))
    changed = sum(len({tuple((s.get("task_id"), s.get("capability")) for s in _steps(p)) for p in plans}) > 1 for plans, _, _ in found)
    return _share(changed, len(found))


def empty_routing(all_runs: list[dict]) -> dict:
    """The share of router messages that assign nothing."""
    routers = [m for r in all_runs for m in r["messages"] if m.get("name") == "agent_router"]
    return _share(sum(not _assignments(m) for m in routers), len(routers))


def summary(db: sqlite3.Connection, since: str | None = None, chat_ids=None, reasons: dict[str, list[str]] | None = None) -> dict:
    """Every measure over the chosen runs, with the counts each share came from."""
    found = runs(db, since, chat_ids)
    reasons = stored_end_reasons(db, {r["chat_id"] for r in found}) if reasons is None else reasons
    return {
        "runs": len(found),
        "runs_with_an_agent": len(_executed(found)),
        "performance": {
            "turns_per_agent_run": turns_per_agent_run(found),
            "handoff_seconds": handoff_seconds(db, found),
            "prompt_tokens": prompt_tokens(db, found),
            "most_runs_of_one_agent": most_runs_of_one_agent(found),
            "most_agent_runs": most_agent_runs(found),
            "stalled_runs": stalled_runs(found),
        },
        "accuracy": {
            "ending_in_summary": ending_in_summary(found),
            "ran_without_approval": ran_without_approval(found),
            "end_reasons": end_reasons(found, reasons),
        },
        "deviation": {
            "identical_task_text": identical_task_text(found),
            "different_agent": different_agent(found),
            "plan_match": plan_match(found),
            "plan_changed_after_approval": plan_changed_after_approval(found),
            "empty_routing": empty_routing(found),
        },
        "aligner_answers": aligner_answers(found),
    }


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Print the task loop's path metrics as JSON.")
    parser.add_argument("--db", required=True)
    parser.add_argument("--since", help="only chats created at or after this ISO 8601 time")
    parser.add_argument("--chats", help="only these chat ids, separated by commas")
    args = parser.parse_args(argv)
    db = connect(args.db)
    print(json.dumps(summary(db, args.since, args.chats.split(",") if args.chats else None), indent=2))
    db.close()


if __name__ == "__main__":
    main()

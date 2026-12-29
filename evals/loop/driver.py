"""Run tasks through a running backend the way an outside agent does, and write one RunRecord per run as a line of JSON.

    .venv/bin/python -m evals.loop.driver --label before --smoke --db <daxagent.db> --out runs.jsonl

It talks to /hands/mcp: start_run, then next_event and answer (policy.py) until the run's completion. Runs go one at a
time. The task files and --db are paths on the backend's machine, so the driver runs there too.
"""

import argparse
import asyncio
import json
import os
import sys
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path

import httpx
from mcp import ClientSession
from mcp.client.streamable_http import streamablehttp_client

from evals.loop import checks, fixtures, policy, tasks
from evals.loop.schema import RunRecord, Task

POLL_S = 25  # the most one next_event call waits
PAUSE_S = 1.0  # between polls that brought nothing: a queued run answers at once
OVER = ("done", "failed", "cancelled")


class Session:
    """One MCP connection: `call` runs a tool of /hands/mcp and gives back its result."""

    def __init__(self, client: ClientSession) -> None:
        self.client = client

    async def call(self, tool: str, **args) -> dict:
        result = await self.client.call_tool(tool, args)
        text = "".join(getattr(c, "text", "") for c in result.content)
        if result.isError:
            raise RuntimeError(f"{tool}: {text}")
        return result.structuredContent or json.loads(text)


def connector(url: str, key: str):
    """What opens a new Session; each run gets its own, so a broken connection costs one run."""

    @asynccontextmanager
    async def connect() -> AsyncIterator[Session]:
        async with streamablehttp_client(url, headers={"Authorization": f"Bearer {key}"}) as (read, write, _):
            async with ClientSession(read, write) as client:
                await client.initialize()
                yield Session(client)

    return connect


async def drive(session, task: Task, request: str, files: list[str], chat_id: str, asked: dict[str, int]) -> dict:
    """One request from start_run to its end: {chat_id, summary, error, timed_out}. `asked` counts answers by kind."""
    started = await session.call("start_run", task=request, files=files, chat_id=chat_id)
    key, out = started["key"], {"chat_id": started["chat_id"], "summary": "", "error": "", "timed_out": False}
    deadline = time.monotonic() + task.timeout_s
    while True:
        left = deadline - time.monotonic()
        if left <= 0:
            await session.call("cancel", id=started["id"])  # it would go on, and the next run would queue behind it
            return {**out, "timed_out": True, "error": f"no end within {task.timeout_s}s"}
        polled = await session.call("next_event", key=key, timeout=max(1, int(min(POLL_S, left))))
        for event in polled["events"]:
            if event["type"] == "summary":
                out["summary"] = event.get("text") or ""
            elif event["type"] == "error":
                out["error"] = event.get("message") or "unknown error"
            elif event["type"] == "input_request":
                await _answer(session, task, key, event, asked)
            elif event["type"] == "completion":
                status = event.get("status")
                why = out["error"] or (event.get("result") or {}).get("reason") or f"completion status {status}"
                return {**out, "error": "" if status == "complete" else why}
        if polled.get("closed"):
            return {**out, "error": out["error"] or "the run closed without a completion"}
        if not polled["events"]:
            # an error that ends a run has no completion after it: the task's own state says whether it is over
            if out["error"] and (await session.call("task_status", key=key)).get("state") in OVER:
                return out
            await asyncio.sleep(PAUSE_S)


async def _answer(session, task: Task, key: str, event: dict, asked: dict[str, int]) -> None:
    question = event.get("question") or {}
    kind = policy.kind(question)
    reply = policy.reply(task, question, asked.get(kind, 0))
    asked[kind] = asked.get(kind, 0) + 1
    text = reply if isinstance(reply, str) else json.dumps(reply)
    result = await session.call("answer", key=key, response=text, request_id=str(event.get("request_id") or ""))
    if not result.get("ok"):
        print(f"  answer not applied: {result.get('reason')}", file=sys.stderr)


def _gaia():
    """The GAIA module, or None when it is not there."""
    try:
        from evals.loop import gaia
    except ImportError:
        return None
    return gaia


def grade(record: RunRecord, task: Task, db: str) -> tuple[bool | None, str]:
    if record.error:
        return False, record.error
    if task.check:
        if not db:
            return None, f"{task.check} not run: no --db"
        try:
            return getattr(checks, task.check)(record, db, **task.check_args)
        except Exception as e:  # a check that cannot read is not a failed run
            return None, f"{task.check} could not run: {e}"
    if task.expected:
        if not (gaia := _gaia()):
            return None, "not compared: evals.loop.gaia is missing"
        passed = gaia.score(record.answer, task.expected)
        return passed, "matches the expected answer" if passed else "differs from the expected answer"
    return None, ""


async def run_one(connect, task: Task, label: str, repeat: int, db: str) -> RunRecord:
    """One run of one task, followups included, graded."""
    started_at, began = datetime.now(timezone.utc).isoformat(), time.monotonic()
    asked: dict[str, int] = {}
    out = {"chat_id": "", "summary": "", "error": "", "timed_out": False}
    first = task.request + (tasks.FINAL if task.source == "gaia" else "")
    try:
        async with connect() as session:
            for i, request in enumerate([first, *task.followups]):
                out = await drive(session, task, request, task.files if i == 0 else [], out["chat_id"], asked)
                if out["error"]:
                    break
    except Exception as e:  # one broken run must not stop the set
        out["error"] = out["error"] or f"{type(e).__name__}: {e}"
    gaia = _gaia()
    record = RunRecord(label=label, task_id=task.id, tier=task.tier, source=task.source, repeat=repeat, chat_id=out["chat_id"],
                       started_at=started_at, ended_at=datetime.now(timezone.utc).isoformat(), seconds=round(time.monotonic() - began, 1),
                       timed_out=out["timed_out"], error=out["error"], questions=sum(asked.values()),
                       answer=(gaia and gaia.final_answer(out["summary"])) or out["summary"], expected=task.expected)
    record.passed, record.check = grade(record, task, db)
    return record


@asynccontextmanager
async def set_up(task: Task, url: str) -> AsyncIterator[None]:
    """What a task needs in the backend while it runs: C1's failing agent, added over the app's HTTP API and then removed."""
    if "failing-agent" not in task.needs:
        yield
        return
    base = url.rstrip("/").removesuffix("/hands/mcp")
    params = {"user_id": os.getenv("DAXAGENT_OWNER") or "local_user"}  # whose workspace /hands/mcp acts in
    async with httpx.AsyncClient(base_url=base, params=params, timeout=30) as http:

        async def save(agents: list[dict]) -> None:
            (await http.put("/agents/prefs/custom_agents", json={"value": agents})).raise_for_status()

        found = await http.get("/agents/prefs/custom_agents")
        found.raise_for_status()
        theirs = [a for a in found.json()["value"] if a["name"] != tasks.FAILING_AGENT["name"]]
        await save([*theirs, tasks.FAILING_AGENT])
        try:
            yield
        finally:
            await save(theirs)


def skip_reason(task: Task, have: set[str]) -> str:
    missing = [n for n in task.needs if n not in have and tasks.NEEDS.get(n) != ""]
    return "; ".join(tasks.NEEDS.get(n) or f"needs {n}: connect it, then pass --have {n}" for n in missing)


def select(args: argparse.Namespace) -> list[Task]:
    ids = list(tasks.SMOKE) if args.smoke else [i for i in args.tasks.split(",") if i]
    pool = list(tasks.TASKS) if ids or args.source != "gaia" else []
    wants_gaia = set(ids) - {t.id for t in pool} if ids else args.source != "product"
    if wants_gaia:
        if not (gaia := _gaia()):
            raise SystemExit("GAIA tasks need evals/loop/gaia.py, which is missing")
        pool += gaia.load_tasks()
    if unknown := set(ids) - {t.id for t in pool}:
        raise SystemExit(f"unknown task ids: {', '.join(sorted(unknown))}")
    return [t for t in pool if (not ids or t.id in ids) and (not args.tier or t.tier == args.tier)]


def parse(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--url", default="http://localhost:8011/hands/mcp")
    p.add_argument("--key", default=os.getenv("DAXAGENT_EVAL_KEY", ""), help="a DAX MCP key (else env DAXAGENT_EVAL_KEY)")
    p.add_argument("--db", default="", help="the backend's database file, read by the checks")
    p.add_argument("--label", required=True, help="the version under test, e.g. before")
    p.add_argument("--out", default="", help="JSON-lines file, appended to")
    p.add_argument("--repeats", type=int, default=3)
    p.add_argument("--tasks", default="", help="comma-separated task ids")
    p.add_argument("--tier", choices=("easy", "hard", "complex"))
    p.add_argument("--source", choices=("product", "gaia", "all"), default="product")
    p.add_argument("--smoke", action="store_true", help=f"{', '.join(tasks.SMOKE)}, once each")
    p.add_argument("--have", default="", help="comma-separated needs that are met, e.g. obscura")
    p.add_argument("--dry-run", action="store_true", help="list what would run and what would be skipped")
    args = p.parse_args(argv)
    if args.smoke:
        args.repeats = 1
    if not args.dry_run:
        if not args.out or not args.key:
            p.error("--out and --key (or DAXAGENT_EVAL_KEY) are needed to run")
        if args.db and not Path(args.db).is_file():
            p.error(f"no database file at {args.db}")
    return args


async def run(args: argparse.Namespace, connect) -> None:
    have = {n for n in args.have.split(",") if n}
    selected = select(args)
    if args.dry_run:
        for t in selected:
            why = skip_reason(t, have)
            print(f"{t.id}  skip: {why}" if why else f"{t.id}  run x{args.repeats}")
        return
    fixtures.write()
    db = str(Path(args.db).resolve()) if args.db else ""
    Path(args.out).parent.mkdir(parents=True, exist_ok=True)
    for task in selected:
        if why := skip_reason(task, have):
            print(f"{task.id} skipped: {why}")
            continue
        for repeat in range(1, args.repeats + 1):
            try:
                async with set_up(task, args.url):
                    record = await run_one(connect, task, args.label, repeat, db)
                    with open(args.out, "a") as f:  # before the clean-up, so a failed one does not lose the run
                        f.write(json.dumps(record.to_json()) + "\n")
                    print(f"{task.id} #{repeat}: passed={record.passed} {record.seconds}s {record.check}")
            except httpx.HTTPError as e:
                print(f"{task.id}: the backend's HTTP API refused its set-up or clean-up ({e})", file=sys.stderr)
                break


def main() -> None:
    args = parse()
    asyncio.run(run(args, connector(args.url, args.key)))


if __name__ == "__main__":
    main()

"""Compare versions of the task loop from the driver's results and the stored history (orchestrator/LOOP_REVIEW.md, section 6.4).

`python -m evals.loop.report --db PATH --results a.jsonl [b.jsonl ...] --out report.md`. A label is a version under test;
labels are compared in the order they first appear in the files given.
"""

import argparse
import json
from pathlib import Path
from typing import get_args

from evals.loop import metrics
from evals.loop.schema import Tier

TIERS = get_args(Tier)
NONE = "not measured"


def read_records(paths: list[str]) -> list[dict]:
    """The RunRecord lines of every results file, in order."""
    return [json.loads(line) for path in paths for line in Path(path).read_text(encoding="utf-8").splitlines() if line.strip()]


def _grouped(records: list[dict], key: str) -> dict[str, list[dict]]:
    groups: dict[str, list[dict]] = {}
    for record in records:
        groups.setdefault(record[key], []).append(record)
    return groups


def _run_passed(record: dict) -> bool | None:
    """A run that timed out or errored counts as failed, whatever its check said."""
    return False if record.get("timed_out") or record.get("error") else record.get("passed")


def _task_passed(records: list[dict]) -> bool | None:
    """Passed by most of the task's checked repeats; None when none was checked."""
    checked = [p for p in map(_run_passed, records) if p is not None]
    return sum(checked) * 2 > len(checked) if checked else None


def _number(value) -> str:
    return NONE if value is None else f"{value:,.10g}"


def _percent(share: dict) -> str:
    return NONE if share["share"] is None else f"{share['share']:.0%} ({share['count']} of {share['of']})"


def _table(headers: list[str], rows: list[list[str]]) -> list[str]:
    lines = [headers, ["---"] * len(headers), *rows]
    return [f"| {' | '.join(cells)} |" for cells in lines] + [""]


def _accuracy_cells(records: list[dict]) -> list[str]:
    tasks = [_task_passed(r) for r in _grouped(records, "task_id").values()]
    checked = [p for p in tasks if p is not None]
    single = [p for p in map(_run_passed, records) if p is not None]
    unchecked = f", {len(tasks) - len(checked)} not checked" if len(checked) < len(tasks) else ""
    return [
        f"{sum(checked)} of {len(checked)}{unchecked}" if checked else NONE,
        _percent({"share": sum(single) / len(single), "count": sum(single), "of": len(single)}) if single else NONE,
        f"{sum(bool(r.get('timed_out')) for r in records)} / {sum(bool(r.get('error')) and not r.get('timed_out') for r in records)}" if records else NONE,
    ]


def _seconds_cell(records: list[dict]) -> str:
    """The mean run time of each repeat, then the mean and range of those."""
    means = [sum(r["seconds"] for r in group) / len(group) for group in _grouped(records, "repeat").values()]
    return f"{sum(means) / len(means):.1f} ({min(means):.1f} to {max(means):.1f})" if means else NONE


def tier_table(db, records: list[dict]) -> list[str]:
    """Accuracy, performance and deviation of one label, a row per tier."""
    headers = [
        "Tier",
        "Tasks passed (tasks, by majority of repeats)",
        "Single runs passed (% of checked runs)",
        "Timed out / errored (runs)",
        "Seconds per run (s: mean, range over repeats)",
        "Orchestration turns per agent run (turns)",
        "Task text identical to plan (% of matched assignments)",
        "Ran as approved (% of approved, completed runs)",
    ]
    rows = []
    for tier in TIERS:
        mine = [r for r in records if r["tier"] == tier]
        path = metrics.summary(db, chat_ids=[r["chat_id"] for r in mine])
        rows.append(
            [
                tier,
                *_accuracy_cells(mine),
                _seconds_cell(mine),
                _number(path["performance"]["turns_per_agent_run"]["ratio"]),
                _percent(path["deviation"]["identical_task_text"]),
                _percent(path["deviation"]["plan_match"]),
            ]
        )
    return _table(headers, rows)


def _path_cells(path: dict) -> dict[str, str]:
    """Every path metric of section 6.2 as text, by its row name."""
    performance, accuracy, deviation = path["performance"], path["accuracy"], path["deviation"]
    found = path["runs"] > 0
    stalled, ends = performance["stalled_runs"], accuracy["end_reasons"]
    return {
        "Orchestration turns per agent run (turns)": _number(performance["turns_per_agent_run"]["ratio"]),
        "Plan update to router answer, median (s)": _number(performance["handoff_seconds"]["median_s"]),
        "Largest orchestration prompt (tokens)": _number(performance["prompt_tokens"]["largest"]),
        "Median orchestration prompt (tokens)": _number(performance["prompt_tokens"]["median"]),
        "Most runs of one agent in a run (assignments)": _number(performance["most_runs_of_one_agent"]),
        "Most agent runs in a run (agent runs)": _number(performance["most_agent_runs"]),
        f"Runs with {metrics.STALL} or more messages in a row and no step finished (runs)": f"{stalled['count']} of {stalled['of']}" if found else NONE,
        "Longest stretch with no step finished (messages)": _number(stalled["longest"]),
        "Runs with an agent that end in a summary (%)": _percent(accuracy["ending_in_summary"]),
        "Runs where agents ran on an unapproved retried plan (runs)": _number(accuracy["ran_without_approval"] if found else None),
        "How runs ended (runs by recorded reason)": ", ".join(f"{k} {v}" for k, v in sorted(ends["reasons"].items())) if ends else NONE,
        "Task text identical to plan (%)": _percent(deviation["identical_task_text"]),
        "Different agent than the plan step (%)": _percent(deviation["different_agent"]),
        "Ran as approved (%)": _percent(deviation["plan_match"]),
        "Step list changed after approval (%)": _percent(deviation["plan_changed_after_approval"]),
        "Router messages that assign nothing (%)": _percent(deviation["empty_routing"]),
    }


def path_table(db, by_label: dict[str, list[dict]]) -> list[str]:
    cells = [_path_cells(metrics.summary(db, chat_ids=[r["chat_id"] for r in records])) for records in by_label.values()]
    return _table(["Metric", *by_label], [[name, *(c[name] for c in cells)] for name in cells[0]])


def agreement(db, records: list[dict]) -> dict[str, dict]:
    """Per tier, how often a task's repeats ran the same agents in the same order and gave the same final answer."""
    ran: dict[str, list] = {}
    for run in metrics.runs(db, chat_ids=[r["chat_id"] for r in records]):
        ran.setdefault(run["chat_id"], []).extend(metrics.agents_run(run["messages"]))
    result = {}
    for tier in TIERS:
        repeated = [g for g in _grouped([r for r in records if r["tier"] == tier], "task_id").values() if len(g) > 1]
        agents = [len({tuple(ran[r["chat_id"]]) for r in g}) == 1 for g in repeated if all(r["chat_id"] in ran for r in g)]
        texts = [{" ".join(r.get("answer", "").split()).casefold() for r in g} for g in repeated]
        answers = [len(t) == 1 for t in texts if t != {""}]
        result[tier] = {name: {"share": sum(v) / len(v) if v else None, "count": sum(v), "of": len(v)} for name, v in (("agents", agents), ("answer", answers))}
    return result


def agreement_table(db, by_label: dict[str, list[dict]]) -> list[str]:
    rows = []
    for label, records in by_label.items():
        for tier, found in agreement(db, records).items():
            rows.append([label, tier, _percent(found["agents"]), _percent(found["answer"])])
    return _table(["Label", "Tier", "Same agents, same order (% of repeated tasks)", "Same final answer (% of repeated tasks)"], rows)


def changed_table(by_label: dict[str, list[dict]]) -> list[str]:
    """Every task whose pass result differs between the first and the last label."""
    first, last = list(by_label)[0], list(by_label)[-1]
    before, after = _grouped(by_label[first], "task_id"), _grouped(by_label[last], "task_id")
    rows = []
    for task_id in before:
        old, new = _task_passed(before[task_id]), _task_passed(after[task_id]) if task_id in after else None
        if old is None or new is None or old == new:
            continue
        cells = [task_id, before[task_id][0]["tier"]]
        for passed, group in ((old, before[task_id]), (new, after[task_id])):
            cells += ["passed" if passed else "failed", ", ".join(r["chat_id"] for r in group)]
        rows.append(cells)
    title = [f"## Tasks whose result changed from {first} to {last}", ""]
    if not rows:
        return [*title, "No task checked under both labels changed its result.", ""]
    return title + _table(["Task", "Tier", f"{first} result", f"{first} chat ids", f"{last} result", f"{last} chat ids"], rows)


def build(db, records: list[dict]) -> str:
    """The whole report as markdown."""
    by_label = _grouped(records, "label")
    if not by_label:
        return "# Task loop comparison\n\nNo runs: not measured.\n"
    lines = ["# Task loop comparison", ""]
    for label, mine in by_label.items():
        lines += [f"## {label}: by tier", "", *tier_table(db, mine)]
    lines += ["## Path metrics", "", *path_table(db, by_label)]
    lines += ["## Agreement between repeats", "", *agreement_table(db, by_label)]
    if len(by_label) > 1:
        lines += changed_table(by_label)
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Write the markdown comparison of the task loop's versions.")
    parser.add_argument("--db", required=True)
    parser.add_argument("--results", nargs="+", required=True)
    parser.add_argument("--out", required=True)
    args = parser.parse_args(argv)
    db = metrics.connect(args.db)
    Path(args.out).write_text(build(db, read_records(args.results)), encoding="utf-8")
    db.close()


if __name__ == "__main__":
    main()

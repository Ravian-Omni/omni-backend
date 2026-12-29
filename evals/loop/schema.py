"""The two records every part of the loop evaluation shares: a task to run, and what one run of it produced.

The driver reads tasks and writes one RunRecord per run as a line of JSON; the report reads those lines and joins them to
the stored chat history by chat_id. See orchestrator/LOOP_REVIEW.md, section 5.
"""

from dataclasses import asdict, dataclass, field
from typing import Literal

Tier = Literal["easy", "hard", "complex"]
Source = Literal["gaia", "product"]
# The kinds of question a run can put to the person; a task's `answers` overrides the default reply for a kind.
QUESTION_KINDS = ("form", "plan", "spend", "send", "other")


@dataclass
class Task:
    """One request to run end to end, with how to answer its questions and how to check its result."""

    id: str
    tier: Tier
    source: Source
    request: str
    files: list[str] = field(default_factory=list)  # absolute paths of the files attached to the request
    expected: str = ""  # the one right answer, when the task has one (every GAIA task does)
    answers: dict[str, str] = field(default_factory=dict)  # question kind -> reply, over the default policy
    followups: list[str] = field(default_factory=list)  # later requests sent in the same chat, each after the run before it ends
    check: str = ""  # name of a function in checks.py; "" means the answer is compared to `expected`
    check_args: dict = field(default_factory=dict)
    needs: list[str] = field(default_factory=list)  # what must be connected for the task to be feasible, e.g. ["obscura"]
    timeout_s: int = 900


@dataclass
class RunRecord:
    """What one run of one task produced: enough to grade it and to find its stored history."""

    label: str  # the version under test, e.g. "before" or "phase1"
    task_id: str
    tier: Tier
    source: Source
    repeat: int  # 1-based: which of the task's runs for this label
    chat_id: str
    started_at: str  # ISO 8601, UTC
    ended_at: str
    seconds: float
    timed_out: bool = False
    error: str = ""  # "" when the run ended by itself
    questions: int = 0  # how many questions the answer policy replied to
    answer: str = ""  # the final answer: the text after "FINAL ANSWER:" when the summary has one, else the summary
    expected: str = ""
    passed: bool | None = None  # None when the task has no check
    check: str = ""  # what was checked, or why it failed

    def to_json(self) -> dict:
        return asdict(self)

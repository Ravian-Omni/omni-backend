"""How the driver answers the questions a run asks, the same way for every version under test.

A question is the `question` of an input_request event from /hands/mcp (services/task_status.question_of).
"""

from evals.loop.schema import Task

# question["kind"] on the interface -> a kind of schema.QUESTION_KINDS; every other one (choose, review, provide_data, text) is "other"
KINDS = {"clarify": "form", "plan_approval": "plan", "credit_request": "spend", "send_approval": "send"}
DEFAULTS: dict[str, str | dict] = {
    "form": {"action": "skip"},  # go with the stated assumptions
    "plan": "yes",
    "spend": "no",
    "send": "no",
    "other": "Use your defaults",
}


def kind(question: dict) -> str:
    """Which of the policy's kinds a question is."""
    return KINDS.get(str(question.get("kind")), "other")


def reply(task: Task, question: dict, asked_before: int = 0) -> str | dict:
    """The answer to a question: the task's own `answers[kind]` when it has one, else the default.

    A task's value written as answers separated by " || " is used in order, one for each time a question of that
    kind was asked before (`asked_before`), and the last one repeats after that.
    """
    k = kind(question)
    if k not in task.answers:
        return DEFAULTS[k]
    ordered = task.answers[k].split(" || ")
    return ordered[min(asked_before, len(ordered) - 1)]

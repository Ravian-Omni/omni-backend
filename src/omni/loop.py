"""What happens next in a task run, decided from the chat's stored messages alone.

Every function is pure: it takes the messages (oldest first, each with "name" and "content") and keeps nothing between
calls, so any process can continue any run.
"""

import ast
import json
import re
import uuid
from typing import Any, NamedTuple

REQUEST = "chat_manager"
JUDGE = "judge_question"
CONVERSATION = "conversation_agent"
CLARIFIER = "clarifier"
FORM = "user_form"
PLANNER = "planner_agent"
ACCEPT = "get_user_acceptance"
ALIGNER = "agent_aligner"
ROUTER = "agent_router"
CALLER = "agent_caller"
EXECUTOR = "agent_executor"
VERIFY = "manual_verification"
INPUT = "user_input"
WRAP_UP = "process_completion_agent"
NOTE = "Admin"  # the name code-written notes carry; src.omni.memory.LEDGER

EMPTY_PLAN_NOTE = ("Your plan has no steps, but no agent has been tried in this run. Every agent listed to you is switched on and "
                   "connected; what earlier runs could not reach is not a reason to skip this one. Plan the steps with those agents.")
SKIPPED = "The user skipped the questions. Proceed with the stated assumptions and sensible defaults; do not ask again."
SETTLE_NOTE = ("Your plan says completed but some tasks are still pending. Give every task its real status: completed, failed, "
               "or pending if it still has to run.")

MAX_SAME_PLAN_ANSWERS = 3  # the same answer to "Approve the plan?" this many times in a row ends the run
MAX_AGENT_RUNS = 12  # agent results before the person is asked whether to continue
MAX_STEP_TRIES = 3
MAX_BUDGET_CARDS = 3

_VERIFICATION = ("manual_verification", "user_verification")
_STOP_BUDGET = "Stop here and summarise"
_STOP_TASK = "Stop the task"
_SKIP_STEP = "Skip this step"
_ARTIFACT_ID = re.compile(r"\b[a-z][a-z_]*-[0-9a-f]{8}\b")  # lead_list-e08b8f59


class Decision(NamedTuple):
    """Who speaks next (None ends the run); a note is appended to the chat and sent to that speaker first."""

    speaker: str | None
    note: str = ""


def _json(content: Any) -> dict | None:
    """The JSON object a message carries, or None."""
    try:
        data = json.loads(content)
    except (TypeError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _after(messages: list, name: str) -> list:
    """The messages after the latest one with this name; all of them when there is none."""
    return messages[next((i for i in range(len(messages) - 1, -1, -1) if messages[i].get("name") == name), -1) + 1:]


# A reply to the plan that only says yes; anything else is a change the planner works in.
_APPROVAL = re.compile(r"^\s*(yes|yep|yeah|yup|y|ok|okay|sure|proceed|continue|go ahead|go for it|go|do it|sounds good|approve it|approved?|looks good|lgtm)"
                       r"([\s,.!]+(yes|ok|okay|sure|looks good|sounds good|go ahead|go for it|do it|proceed|please|thanks))*[\s.!]*$", re.I)


def is_approval(content: Any) -> bool:
    """Whether a reply only says yes."""
    return bool(_APPROVAL.match(str(content or "")))


def same_plan_answer(messages: list) -> int:
    """How many plan-approval answers in a row, ending with the last message, are the same text."""
    answers = [str(m.get("content") or "").strip().lower() for m in messages if m.get("name") == ACCEPT]
    return next((i for i, a in enumerate(reversed(answers)) if a != answers[-1]), len(answers))


def skipped_verification(messages: list) -> bool:
    """The user skipped a "Your call" form (manual_verification's) since their last request."""
    start = max((i for i, m in enumerate(messages) if m.get("name") == REQUEST), default=0)
    asker = None
    for m in messages[start:]:
        if m.get("name") in (CLARIFIER, VERIFY):
            asker = m.get("name")
        elif m.get("name") == FORM and asker == VERIFY and str(m.get("content") or "").startswith(SKIPPED):
            return True
    return False


def request_text(content: Any) -> str:
    """The text of a request: chat_manager's content is str({"task": ..., "files": ...})."""
    try:
        parsed = ast.literal_eval(str(content or ""))
    except (ValueError, SyntaxError):
        return str(content or "")
    return str(parsed.get("task") or "") if isinstance(parsed, dict) else str(content)


def assignments(messages: list) -> list[dict]:
    """The task assignments of the router's latest message."""
    for m in reversed(messages):
        if m.get("name") == ROUTER:
            try:
                return [a for a in json.loads(m["content"]).get("task_assignments") or [] if isinstance(a, dict)]
            except (TypeError, ValueError, KeyError, AttributeError):
                return []
    return []


def assigned(messages: list) -> set[str]:
    """The capabilities the router's latest assignment names."""
    return {str(a.get("capability")) for a in assignments(messages)}


def direct_calls(messages: list, tools: list) -> list | None:
    """The tool calls for the router's assignment just made, when every agent it names takes only the task
    (personas, specialists, email_sender); None leaves the pick to the caller model (an app tool's own fields)."""
    if not messages or messages[-1].get("name") != ROUTER:
        return None
    takes_task = {t["function"]["name"] for t in tools if set(t["function"].get("parameters", {}).get("properties") or {}) == {"query"}}
    tasks = assignments(messages)
    if not tasks or any(a.get("capability") not in takes_task or not a.get("task") for a in tasks):
        return None
    return [{"id": f"call_{uuid.uuid4().hex[:24]}", "type": "function",
             "function": {"name": a["capability"], "arguments": json.dumps({"query": _brief(a)})}} for a in tasks]


def _brief(assignment: dict) -> str:
    """What the agent is sent: the task, and what earlier steps saved, which is all it knows of them."""
    inputs = assignment.get("inputs")
    return str(assignment["task"]) + (f"\n\nSaved earlier in this task: {', '.join(inputs)}" if inputs else "")


def empty_first_plan(messages: list) -> bool:
    """The run's first plan has no steps and no agent has run yet: a task closed on a guess that nothing can do it
    (817f8f3c), not on a try. Asked again once; a second empty plan stands."""
    run = _after(messages, WRAP_UP)
    try:
        empty = not json.loads(run[-1]["content"]).get("breakdown")
    except (TypeError, ValueError, KeyError, AttributeError, IndexError):
        return False
    return empty and not any(m.get("name") in (EXECUTOR, ROUTER) or m.get("content") == EMPTY_PLAN_NOTE for m in run)


def caller_stopped_mid_plan(messages: list) -> bool:
    """The caller answered in prose (blocked, a detail missing, a step it did not run) while the plan has steps left."""
    if len(messages) < 2 or messages[-2].get("name") != CALLER:
        return False
    latest = next((m for m in reversed(messages) if m.get("name") == PLANNER), None)
    try:
        return json.loads(latest["content"]).get("overall_status") != "completed"
    except (TypeError, ValueError, KeyError, AttributeError):
        return False


def has_pending_plan(messages: list) -> bool:
    """Whether an approved plan still has work left: approved, not marked completed, and not yet wrapped up."""
    approved = False
    for message in reversed(messages):
        name = message.get("name")
        if name == WRAP_UP:
            return False
        if name == ACCEPT:
            approved = approved or is_approval(message.get("content"))
        elif name == PLANNER:
            try:
                status = json.loads(message.get("content") or "{}").get("overall_status")
            except (TypeError, ValueError, AttributeError):
                return False
            return approved and status != "completed"
    return False


def plan(messages: list) -> dict:
    """This run's latest plan; {} when there is none."""
    latest = next((m for m in reversed(_after(messages, WRAP_UP)) if m.get("name") == PLANNER), {})
    return _json(latest.get("content")) or {}


def steps(plan: dict) -> list[dict]:
    """The plan's steps."""
    breakdown = plan.get("breakdown")
    return [s for s in breakdown if isinstance(s, dict)] if isinstance(breakdown, list) else []


def pending(plan: dict) -> list[dict]:
    """The steps still to run, in order."""
    return [s for s in steps(plan) if s.get("status") == "pending"]


def is_verification(step: dict) -> bool:
    """Whether the step is a question for the person rather than work for an agent."""
    return str(step.get("capability", "")).lower() in _VERIFICATION


def next_steps(plan: dict) -> list[dict]:
    """The steps to run now: the first pending one and those the planner marked to run alongside it.

    A verification step is a gate, so it never runs alongside an agent step.
    """
    every = steps(plan)
    first = next((i for i, s in enumerate(every) if s.get("status") == "pending"), None)
    if first is None:
        return []
    group = [every[first]]
    for step in every[first + 1:]:
        if is_verification(group[0]) or step.get("status") != "pending" or step.get("parallel") is not True or is_verification(step):
            break
        group.append(step)
    return group


def step_text(step: dict) -> str:
    """What the step's agent is given: the planner's own words."""
    text = re.sub(r"^\s*\[[ xX]\]\s*", "", str(step.get("task") or ""))
    return f"{text}\n\nDetails: {step['details']}" if step.get("details") else text


def saved(messages: list) -> list[str]:
    """The artifact ids this request's agents reported, first seen first."""
    found = (i for m in _after(messages, REQUEST) if m.get("name") == EXECUTOR for i in _ARTIFACT_ID.findall(str(m.get("content") or "")))
    return list(dict.fromkeys(found))


def _guard(message: dict) -> dict | None:
    """The guard form this message is, if it is one."""
    form = _json(message.get("content")) if message.get("name") == VERIFY else None
    return form if form and "guard" in form else None


def _since_card(messages: list, guard: str, step_id: Any = None) -> list:
    """This request's messages after the latest guard form of this kind (and, for a step, about this step)."""
    run = _after(messages, REQUEST)
    cards = [i for i, m in enumerate(run) if (g := _guard(m)) and g["guard"] == guard and g.get("guard_step") == step_id]
    return run[cards[-1] + 1:] if cards else run


def _cards(messages: list, guard: str, step_id: Any = None) -> int:
    return sum(1 for m in _after(messages, REQUEST) if (g := _guard(m)) and g["guard"] == guard and g.get("guard_step") == step_id)


def agent_runs(messages: list) -> int:
    """Agent results since the person was last asked about the budget."""
    return sum(1 for m in _since_card(messages, "budget") if m.get("name") == EXECUTOR)


def budget_cards(messages: list) -> int:
    """How often this request asked whether to go past the budget."""
    return _cards(messages, "budget")


def step_tries(messages: list, step: dict) -> int:
    """How often this step was handed to its agent since the person was last asked about it."""
    wanted = (step.get("task_id"), step.get("capability"))
    return sum(1 for m in _since_card(messages, "step_repeat", step.get("task_id"))
               if m.get("name") == ROUTER and any((a.get("task_id"), a.get("capability")) == wanted for a in assignments([m])))


def step_cards(messages: list, step: dict) -> int:
    """How often this request asked what to do with this step."""
    return _cards(messages, "step_repeat", step.get("task_id"))


def _skip_chosen(messages: list, step: dict) -> bool:
    """The person answered the latest card about this step with "Skip this step"."""
    answer = next((m for m in _since_card(messages, "step_repeat", step.get("task_id")) if m.get("name") == FORM), {})
    return any(line.endswith(f": {_SKIP_STEP}") for line in str(answer.get("content") or "").splitlines())


def _aligned(messages: list, reason: str, step: dict) -> int:
    """How many aligner answers in this request gave this reason about this step."""
    answers = (_json(m.get("content")) or {} for m in _after(messages, REQUEST) if m.get("name") == ALIGNER)
    return sum(1 for a in answers if a.get("reason") == reason and a.get("step") == step.get("task_id"))


def verification_tries(messages: list, step: dict) -> int:
    """How often this request's verification step was sent to the person."""
    return _aligned(messages, "verification_step", step)


def _answer(action: str, reason: str, thought: str, step: dict | None = None, note: str = "") -> dict:
    """The aligner's answer, in the shape the model used so the page and old readers keep working."""
    answer = {"steps": [{"question": "What happens next?", "thought": thought, "action": action}], "final_answer": action,
              "decided_by": "code", "reason": reason, "step": step.get("task_id") if step else None}
    return {**answer, "note": note} if note else answer


def align(messages: list, registered: frozenset = frozenset()) -> dict:
    """Who acts next on the plan; `registered` names the agents and tools that can be called (empty: not checked)."""
    current = plan(messages)
    if not current:
        return _answer("process_completion", "guard_no_plan", "The plan could not be read.")
    group = next_steps(current)
    if not group:
        return _answer("process_completion", "plan_settled", "No step is pending.")
    first = group[0]
    if is_verification(first):
        if verification_tries(messages, first) >= MAX_STEP_TRIES:
            return _answer("process_completion", "guard_verification_repeat", "The same question was asked and the plan did not move.", first)
        return _answer(VERIFY, "verification_step", "The next step is a question for the user.", first)
    unknown = next((s for s in group if registered and s.get("capability") not in registered), None)
    if unknown:
        if _aligned(messages, "unknown_agent", unknown):
            return _answer("process_completion", "guard_unknown_agent", "The step still names no listed agent.", unknown)
        note = (f"Task {unknown.get('task_id')} is given to \"{unknown.get('capability')}\", which is not one of your listed capabilities. "
                "Give it to a listed one, or mark it failed.")
        return _answer(PLANNER, "unknown_agent", "The step names an agent that does not exist.", unknown, note)
    if agent_runs(messages) >= MAX_AGENT_RUNS:
        action = "process_completion" if budget_cards(messages) >= MAX_BUDGET_CARDS else VERIFY
        return _answer(action, "guard_budget", "The limit of agent steps is reached.")
    tries = step_tries(messages, first)
    if step_cards(messages, first):  # the person was asked about this step: it runs once more at most, never if they skipped it
        skipped = _skip_chosen(messages, first)
        if skipped and not _aligned(messages, "skipped_step", first):
            note = (f"The user chose to skip task {first.get('task_id')}. Mark it failed with details \"skipped by the user\" "
                    "and go on with the tasks that do not need it.")
            return _answer(PLANNER, "skipped_step", "The user skipped this step and the plan still has it pending.", first, note)
        if skipped or tries:
            return _answer("process_completion", "guard_step_repeat", "The step is still pending after the user was asked about it.", first)
    elif tries >= MAX_STEP_TRIES:
        return _answer(VERIFY, "guard_step_repeat", "The same step keeps running without finishing.", first)
    return _answer(ROUTER, "next_step", "A step is pending.", first)


def _choice(question_id: str, label: str, options: list, default: str, help_text: str) -> dict:
    return {"id": question_id, "label": label, "type": "choice", "options": [{"label": text, "value": value} for value, text in options],
            "default": default, "required": True, "help": help_text}


def guard_form(messages: list) -> dict | None:
    """The card to show, instead of asking the verification model, when a limit was just reached."""
    last = messages[-1] if messages else {}
    answer = (_json(last.get("content")) or {}) if last.get("name") == ALIGNER else {}
    if answer.get("final_answer") != VERIFY or answer.get("reason") not in ("guard_budget", "guard_step_repeat"):
        return None
    current = plan(messages)
    if answer["reason"] == "guard_budget":
        ran = sum(1 for m in _after(messages, REQUEST) if m.get("name") == EXECUTOR)
        extra = {"guard": "budget"}
        intro = f"{ran} agent steps have run and {len(pending(current))} are still pending."
        question = _choice("guard_budget", "Continue with the remaining steps?", [("continue", "Continue"), ("stop", _STOP_BUDGET)], "stop",
                           "Continuing may use more credits.")
    else:
        step = next((s for s in steps(current) if s.get("task_id") == answer.get("step")), {})
        extra = {"guard": "step_repeat", "guard_step": answer.get("step")}
        intro = f"Step {answer.get('step')} ({step.get('capability')}) has run {step_tries(messages, step)} times without finishing."
        question = _choice("guard_step", "What should happen with this step?", [("retry", "Try once more"), ("skip", _SKIP_STEP), ("stop", _STOP_TASK)],
                           "skip", "The same step keeps coming back unfinished.")
    return {"needs_input": True, **extra, "intro": intro, "questions": [question], "assumptions": []}


def route(messages: list) -> dict:
    """The router's answer: the steps to run now, each with the planner's words and the saved ids they do not name."""
    group, ids, tasks = next_steps(plan(messages)), saved(messages), []
    for step in group:
        text = step_text(step)
        inputs = [i for i in ids if i not in text]
        tasks.append({"task": text, "capability": step.get("capability"), "task_id": step.get("task_id"), **({"inputs": inputs} if inputs else {})})
    return {"task_assignments": tasks,
            "execution_notes": "Steps run in the plan's order." if len(group) < 2 else "These steps can run at the same time.",
            "has_dependencies": len(group) == 1, "decided_by": "code"}


def _asker(messages: list) -> dict:
    """The clarifier or verification message behind the latest form."""
    return next((m for m in reversed(messages) if m.get("name") in (CLARIFIER, VERIFY)), {"name": CLARIFIER})


def _declined_guard(messages: list) -> bool:
    """The last message answers a guard card by skipping it or choosing to stop."""
    if not messages or messages[-1].get("name") != FORM or not _guard(_asker(messages[:-1])):
        return False
    text = str(messages[-1].get("content") or "")
    return text.startswith(SKIPPED) or any(line.endswith((f": {_STOP_BUDGET}", f": {_STOP_TASK}")) for line in text.splitlines())


def _after_plan(messages: list, parsed: dict) -> Decision | None:
    """Where a parsed plan sends the run by itself; None when it has work to approve or carry out."""
    completed = parsed.get("overall_status") == "completed"
    if completed and empty_first_plan(messages):
        return Decision(PLANNER, EMPTY_PLAN_NOTE)
    if completed and pending(parsed):
        asked = any(m.get("content") == SETTLE_NOTE for m in _after(messages, WRAP_UP))
        return Decision(WRAP_UP) if asked else Decision(PLANNER, SETTLE_NOTE)
    if completed or (steps(parsed) and not pending(parsed)):
        return Decision(WRAP_UP)
    return None


def _needs_approval(messages: list) -> bool:
    """Whether the plan just made answers the user (approve it first) rather than an agent's work."""
    for i in range(len(messages) - 2, -1, -1):
        name = messages[i].get("name")
        # skip the notes and the plans they sent back, so a retried plan is still approved
        if name in (NOTE, PLANNER):
            continue
        if name == FORM:
            return _asker(messages[:i]).get("name") == CLARIFIER
        return name in (REQUEST, JUDGE, CLARIFIER, ACCEPT)
    return False


def _after_judge(content: Any) -> Decision:
    verdict = str((_json(content) or {}).get("classification")).lower()
    known = {"task_oriented": CLARIFIER, "conversation": CONVERSATION}.get(verdict)
    return Decision(known or (CLARIFIER if "task_oriented" in str(content or "") else CONVERSATION))


def _after_aligner(content: Any) -> Decision:
    answer = _json(content)
    targets = {ROUTER: ROUTER, VERIFY: VERIFY, "process_completion": WRAP_UP}
    if answer is None:
        return Decision(next((speaker for word, speaker in targets.items() if word in str(content or "")), ROUTER))
    final = str(answer.get("final_answer"))
    if final in (PLANNER, "Planner_Agent"):
        return Decision(PLANNER, str(answer.get("note") or ""))
    return Decision(targets.get(final, ROUTER))


def next_speaker(messages: list, last: str, goal: bool = False) -> Decision:
    """Who speaks after `last`, the speaker of messages[-1]; `goal` marks an outside goal that needs no judge or questions."""
    content = messages[-1].get("content")
    parsed = _json(content) if last == PLANNER else None
    if parsed is not None and (decision := _after_plan(messages, parsed)):
        return decision
    if last == REQUEST and goal:
        return Decision(PLANNER)
    if len(messages) == 1:
        return Decision(JUDGE)
    if last == JUDGE:
        return _after_judge(content)
    if last == ALIGNER:
        return _after_aligner(content)
    if last == CLARIFIER:
        form = _json(content) or {}
        return Decision(FORM if form.get("needs_input") and form.get("questions") else PLANNER)
    if last == FORM:
        return Decision(WRAP_UP if _declined_guard(messages) else PLANNER)
    if last == PLANNER:
        return Decision(ACCEPT if _needs_approval(messages) else ALIGNER)
    if last == ACCEPT:
        if is_approval(content):
            return Decision(ALIGNER)
        return Decision(WRAP_UP if same_plan_answer(messages) >= MAX_SAME_PLAN_ANSWERS else PLANNER)
    if last == VERIFY:
        if not (_json(content) or {}).get("questions"):
            return Decision(INPUT)
        # asked again after a skip, the details it needs have no default: end with what is missing instead of re-asking
        return Decision(WRAP_UP if not _guard(messages[-1]) and skipped_verification(messages[:-1]) else FORM)
    if last == INPUT:
        return Decision(PLANNER)
    if last == ROUTER:
        tasks = (_json(content) or {}).get("task_assignments")
        if not tasks:
            return Decision(WRAP_UP)
        return Decision(VERIFY if all(is_verification(a) for a in tasks if isinstance(a, dict)) else CALLER)
    if last == CALLER:
        return Decision(EXECUTOR if messages[-1].get("tool_calls") else CONVERSATION)
    if last == CONVERSATION and caller_stopped_mid_plan(messages):
        return Decision(INPUT)
    if last == EXECUTOR:
        return Decision(PLANNER)
    if last == REQUEST:
        # only a short go-ahead resumes an unfinished plan; anything longer is a new request
        return Decision(ALIGNER if is_approval(request_text(content)) and has_pending_plan(messages) else JUDGE)
    return Decision(None)


def end_reason(messages: list, stopped: bool = False, error: str = "") -> str:
    """Why the run that started at the last request ended."""
    if error:
        return "error"
    if stopped:
        return "stopped"
    run = _after(messages, REQUEST)
    last = messages[-1] if messages else {}
    name = last.get("name")
    if name == WRAP_UP:
        forms = [i for i, m in enumerate(run) if m.get("name") == FORM]
        if forms and _declined_guard(messages[:len(messages) - len(run) + forms[-1] + 1]):
            return "guard_declined"
        before = messages[-2].get("name") if len(messages) > 1 else None
        if stop := {ACCEPT: "guard_same_plan_answer", VERIFY: "guard_asked_after_skip", ROUTER: "guard_nothing_assigned"}.get(before):
            return stop
        aligned = next((i for i in range(len(run) - 1, -1, -1) if run[i].get("name") == ALIGNER), None)
        reason = str((_json(run[aligned].get("content")) or {}).get("reason") or "") if aligned is not None else ""
        # a guard the user has answered since did not end the run
        return reason if reason.startswith("guard_") and not any(i > aligned for i in forms) else "summary"
    if name == CONVERSATION:
        return "answered"
    if name == ACCEPT and str(last.get("content") or "").strip().upper() == "TERMINATE":
        return "declined"
    return f"ended_at:{name or ''}"

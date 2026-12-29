"""What a stage's model is sent within one run. History between runs is trimmed by memory.compact."""

from typing import Any

from loguru import logger

from src.omni.memory import COMPLETION

SUPERSEDED = ("planner_agent", "agent_aligner", "agent_router")  # each new message restates or replaces its last one
TOOL_FIELDS = ("tool_calls", "tool_responses", "tool_call_id")
STAGES = ("judge_question", "conversation_agent", "clarifier", "planner", "manual_verification", "process_completion", "agent_caller")


def _tool_message(message: dict[str, Any]) -> bool:
    """A tool call or its result: the model API rejects the whole request when one of the pair is missing."""
    return message.get("role") in ("tool", "function") or any(field in message for field in TOOL_FIELDS)


def trim(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The messages without the current run's superseded ones: of its plans, aligner and router messages only the
    latest of each stays. Earlier runs, tool messages and everything else are returned as they are."""
    start = next((i + 1 for i in range(len(messages) - 1, -1, -1) if messages[i].get("name") == COMPLETION), 0)
    latest = {m.get("name"): i for i, m in enumerate(messages) if m.get("name") in SUPERSEDED}
    return [m for i, m in enumerate(messages)
            if i < start or m.get("name") not in SUPERSEDED or i == latest[m["name"]] or _tool_message(m)]


def _trim_or_keep(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """trim, but a failure never breaks a run: the model is then sent everything."""
    try:
        return trim(messages)
    except Exception as e:
        logger.warning(f"Could not trim the transcript, sending it whole: {e}")
        return messages


def install(omni: Any) -> None:
    """Trim what each model-calling stage sends to its model; the stored messages are not changed."""
    for stage in STAGES:
        getattr(omni, stage).register_hook("process_all_messages_before_reply", _trim_or_keep)

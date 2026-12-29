"""The task loop's decisions, as pure functions of the chat's messages (orchestrator/LOOP_REVIEW.md: R1 to R11, W1)."""

import json

from src.omni import loop
from src.omni.loop import Decision
from src.omni.memory import LEDGER


def m(name, content):
    return {"role": "user", "name": name, "content": content}


def step(task_id, capability="lead_finder", status="pending", **extra):
    return {"task_id": task_id, "task": f"do {task_id}", "capability": capability, "status": status, "details": "", **extra}


def plan(*steps, overall="pending"):
    return m("planner_agent", json.dumps({"breakdown": list(steps), "overall_status": overall}))


def routed(task_id=1, capability="lead_finder"):
    return m("agent_router", json.dumps({"task_assignments": [{"task": "x", "capability": capability, "task_id": task_id}]}))


def aligned(messages, registered=frozenset()):
    return m("agent_aligner", json.dumps(loop.align(messages, registered)))


def card(messages):
    """The history after the aligner answered and code showed its guard card."""
    messages = messages + [aligned(messages)]
    return messages + [m("manual_verification", json.dumps(loop.guard_form(messages)))]


REQUEST = m("chat_manager", str({"task": "find buyers", "files": []}))
JUDGE = m("judge_question", '{"classification": "task_oriented"}')
CLARIFIER = m("clarifier", '{"needs_input": false}')
EMPTY = plan(overall="completed")
APPROVED = [REQUEST, plan(step(1)), m("get_user_acceptance", "yes")]
ANSWERED = m("user_form", "User verification answers:\n- Name: Ada")


def test_the_note_name_is_the_ledger_memory_rebuilds():
    assert loop.NOTE == LEDGER


def test_only_a_plain_yes_approves_the_plan():
    for text in ["yes, looks good.", "ok", "okay go ahead", "Proceed", "LGTM", "y", "yeah", "yup", "do it", "go", "go for it",
                 "sounds good", "approve it", "yes please go ahead"]:
        assert loop.is_approval(text), text
    for text in ["Change the plan: drop outreach", "yes but skip enrichment", "no", "TERMINATE", "", "only 10 leads", "ok but make it 5"]:
        assert not loop.is_approval(text), text


def test_a_plan_the_user_asked_to_change_is_not_pending():
    unfinished = m("planner_agent", '{"overall_status": "in_progress"}')
    assert not loop.has_pending_plan([unfinished, m("get_user_acceptance", "Change the plan: drop outreach")])
    assert loop.has_pending_plan([unfinished, m("get_user_acceptance", "yes, looks good.")])


def test_a_your_call_form_asked_again_after_a_skip_ends_the_task():
    ask = m("manual_verification", '{"questions": [{"id": "sender_name", "required": true}]}')
    skip = m("user_form", loop.SKIPPED)
    assert loop.skipped_verification([REQUEST, ask, skip])
    assert not loop.skipped_verification([REQUEST, ask, ANSWERED])
    assert not loop.skipped_verification([REQUEST, m("clarifier", "{}"), skip])  # an intake skip: defaults are fine
    assert not loop.skipped_verification([REQUEST, ask, skip, m("chat_manager", "Here are the details")])
    assert loop.next_speaker([REQUEST, ask, skip, ask], "manual_verification") == Decision("process_completion_agent")


def test_the_same_plan_answer_three_times_in_a_row_ends_the_run():
    def say(t):
        return m("get_user_acceptance", t)

    empty = m("planner_agent", "{}")
    assert loop.same_plan_answer([say("Change X"), empty, say("change x "), empty, say("Change X")]) == 3
    assert loop.same_plan_answer([say("Change X"), empty, say("Change Y")]) == 1
    assert loop.next_speaker([REQUEST, say("Change X"), say("Change X"), say("Change X")], "get_user_acceptance").speaker == "process_completion_agent"
    assert loop.next_speaker([REQUEST, say("Change X")], "get_user_acceptance").speaker == "planner_agent"


def test_only_a_short_go_ahead_resumes_an_unfinished_plan():
    assert loop.is_approval(loop.request_text(str({"task": "ok", "files": []})))
    assert not loop.is_approval(loop.request_text(str({"task": "GOAL: get 3 B2B clients for MarketWatch", "files": []})))
    assert loop.request_text("continue") == "continue"
    ok = m("chat_manager", str({"task": "ok", "files": []}))
    assert loop.next_speaker(APPROVED + [ok], "chat_manager") == Decision("agent_aligner")
    assert loop.next_speaker(APPROVED + [REQUEST], "chat_manager") == Decision("judge_question")
    assert loop.next_speaker([REQUEST], "chat_manager") == Decision("judge_question")
    assert loop.next_speaker([REQUEST], "chat_manager", goal=True) == Decision("planner_agent")


def test_a_caller_that_stops_mid_plan_waits_for_the_users_reply():
    unfinished = m("planner_agent", '{"overall_status": "pending", "breakdown": []}')
    prose = m("agent_caller", "The correction is still pending.")
    said = m("conversation_agent", "The correction is still pending.")
    assert loop.caller_stopped_mid_plan([unfinished, prose, said])
    assert not loop.caller_stopped_mid_plan([m("planner_agent", '{"overall_status": "completed"}'), prose, said])
    assert not loop.caller_stopped_mid_plan([m("judge_question", "conversation"), said])
    assert loop.next_speaker([unfinished, prose, said], "conversation_agent") == Decision("user_input")
    assert loop.next_speaker([REQUEST, said], "conversation_agent") == Decision(None)


def test_the_one_off_email_sender_runs_only_for_a_step_given_to_it():
    router = routed(2, "campaign_builder")
    assert loop.assigned([router, m("agent_caller", None)]) == {"campaign_builder"}
    assert "email_sender" in loop.assigned([router, routed(3, "email_sender")])
    assert loop.assigned([m("agent_router", "not json")]) == set()
    assert loop.assigned([]) == set()


def test_the_caller_runs_the_agent_the_router_named_with_its_task():
    def tool(name, *fields):
        return {"type": "function", "function": {"name": name, "parameters": {"type": "object", "properties": {f: {"type": "string"} for f in fields}}}}

    tools = [tool("campaign_builder", "query"), tool("user_context", "query"), tool("GMAIL_SEND_EMAIL", "recipient_email", "body")]
    router = m("agent_router", json.dumps({"task_assignments": [{"capability": "campaign_builder", "task": "Validate campaign_plan-36033709"}]}))
    [call] = loop.direct_calls([router], tools)
    assert call["function"]["name"] == "campaign_builder" and json.loads(call["function"]["arguments"]) == {"query": "Validate campaign_plan-36033709"}
    assert call["id"].startswith("call_") and call["type"] == "function"
    app = m("agent_router", json.dumps({"task_assignments": [{"capability": "GMAIL_SEND_EMAIL", "task": "x"}]}))
    assert loop.direct_calls([app], tools) is None
    assert loop.direct_calls([routed()], tools) is None
    assert loop.direct_calls([router, m("agent_executor", "done")], tools) is None
    assert loop.direct_calls([m("agent_router", "not json")], tools) is None


def test_a_first_empty_plan_goes_back_to_the_planner_with_the_note_and_a_second_one_stands():
    past = [m("chat_manager", "earlier"), m("agent_executor", "ran"), m("process_completion_agent", "Browser Tool not connected.")]
    messages = past + [REQUEST, EMPTY]
    assert loop.next_speaker(messages, "planner_agent") == Decision("planner_agent", loop.EMPTY_PLAN_NOTE)
    messages += [m(loop.NOTE, loop.EMPTY_PLAN_NOTE), EMPTY]
    assert loop.next_speaker(messages, "planner_agent") == Decision("process_completion_agent")


def test_an_empty_plan_after_agents_ran_closes_the_run():
    messages = [REQUEST, m("agent_router", "{}"), m("agent_executor", "done"), EMPTY]
    assert loop.next_speaker(messages, "planner_agent") == Decision("process_completion_agent")


def test_a_retried_empty_plan_is_still_shown_for_approval():
    messages = [REQUEST, JUDGE, CLARIFIER, EMPTY, m(loop.NOTE, loop.EMPTY_PLAN_NOTE), plan(step(1))]
    assert loop.next_speaker(messages, "planner_agent") == Decision("get_user_acceptance")


def test_the_plan_is_read_from_this_run_only():
    old = [REQUEST, plan(step(1)), m("process_completion_agent", "done")]
    assert loop.plan(old + [REQUEST]) == {}
    assert loop.plan(old + [REQUEST, m("planner_agent", "[1]")]) == {}
    assert loop.plan([REQUEST, m("planner_agent", None)]) == {}
    assert [s["task_id"] for s in loop.pending(loop.plan(old + [REQUEST, plan(step(1, status="failed"), step(2))]))] == [2]
    assert loop.steps({"breakdown": [step(1), "junk"]}) == [step(1)]


def test_next_steps_takes_the_parallel_ones_right_after_the_first_pending():
    def ids(*steps):
        return [s["task_id"] for s in loop.next_steps({"breakdown": list(steps)})]

    assert ids(step(1, status="completed"), step(2), step(3)) == [2]
    assert ids(step(1), step(2, parallel=True), step(3, parallel=True), step(4), step(5, parallel=True)) == [1, 2, 3]
    assert ids(step(1), step(2, status="completed"), step(3, parallel=True)) == [1]
    assert ids(step(1), step(2, "manual_verification", parallel=True)) == [1]
    assert ids(step(1, "user_verification"), step(2, parallel=True)) == [1]
    assert ids() == []
    assert loop.is_verification(step(1, "Manual_Verification")) and not loop.is_verification(step(1))


def test_a_steps_agent_is_given_the_planners_own_words():
    assert loop.step_text({"task": "[ ] Find 20 dentists", "details": "Austin, TX"}) == "Find 20 dentists\n\nDetails: Austin, TX"
    assert loop.step_text({"task": "[x] Find", "details": ""}) == "Find"
    assert loop.step_text({"task": "[X]Find"}) == "Find"
    assert loop.step_text({"task": "Keep [ ] inside"}) == "Keep [ ] inside"


def test_route_assigns_the_next_steps():
    one = loop.route([REQUEST, plan(step(1), step(2))])
    assert one["task_assignments"] == [{"task": "do 1", "capability": "lead_finder", "task_id": 1}]
    assert one["has_dependencies"] is True and one["decided_by"] == "code" and "\n" not in one["execution_notes"]
    two = loop.route([REQUEST, plan(step(1), step(2, "buyer_finder", parallel=True))])
    assert [a["task_id"] for a in two["task_assignments"]] == [1, 2] and two["has_dependencies"] is False


def test_the_aligner_answer_keeps_the_shape_the_page_reads():
    answer = loop.align([REQUEST, plan(step(1))])
    assert answer["final_answer"] == "agent_router" and answer["reason"] == "next_step" and answer["step"] == 1 and answer["decided_by"] == "code"
    assert answer["steps"][0]["action"] == "agent_router" and "note" not in answer
    settled = loop.align([REQUEST, plan(step(1, status="completed"))])
    assert (settled["final_answer"], settled["reason"], settled["step"]) == ("process_completion", "plan_settled", None)
    assert loop.align([REQUEST, plan(step(1, "manual_verification"))])["final_answer"] == "manual_verification"


def tried(times, history=None):
    messages = list(history or [REQUEST, plan(step(1))])
    for _ in range(times):
        messages += [routed(), m("agent_executor", "failed"), plan(step(1))]
    return messages


def test_a_step_that_never_finishes_gets_one_card_then_one_more_try_and_then_ends_the_run():
    assert loop.align(tried(2))["reason"] == "next_step"
    answer = loop.align(tried(3))
    assert (answer["final_answer"], answer["reason"], answer["step"]) == ("manual_verification", "guard_step_repeat", 1)
    shown = card(tried(3))
    assert loop.next_speaker(shown, "manual_verification") == Decision("user_form")
    for reply in ("User verification answers:\n- What should happen with this step?: Try once more", "User verification answer: use Dallas"):
        again = shown + [m("user_form", reply), plan(step(1))]
        assert loop.step_tries(again, step(1)) == 0 and loop.step_cards(again, step(1)) == 1
        assert loop.align(again)["reason"] == "next_step"
        stuck = loop.align(tried(1, again))
        assert (stuck["final_answer"], stuck["reason"]) == ("process_completion", "guard_step_repeat")


def test_a_step_the_user_skipped_never_runs_again():
    skipped = card(tried(3)) + [m("user_form", "User verification answers:\n- What should happen with this step?: Skip this step")]
    assert loop.next_speaker(skipped, "user_form") == Decision("planner_agent")
    moved_on = skipped + [plan(step(1, status="failed"), step(2))]
    assert (loop.align(moved_on)["reason"], loop.align(moved_on)["step"]) == ("next_step", 2)
    kept = skipped + [plan(step(1))]  # the planner left it pending: it is told once, then the run ends
    told = loop.align(kept)
    assert (told["final_answer"], told["reason"]) == ("planner_agent", "skipped_step") and "skip task 1" in told["note"]
    assert loop.next_speaker(kept + [aligned(kept)], "agent_aligner") == Decision("planner_agent", told["note"])
    still = kept + [aligned(kept), m(LEDGER, told["note"]), plan(step(1))]
    assert loop.next_speaker(still, "planner_agent") == Decision("agent_aligner")
    assert (loop.align(still)["final_answer"], loop.align(still)["reason"]) == ("process_completion", "guard_step_repeat")
    assert loop.end_reason(still + [aligned(still), m("process_completion_agent", "s")]) == "guard_step_repeat"


def test_a_verification_step_asked_three_times_without_moving_ends_the_run():
    messages = [REQUEST, plan(step(1, "manual_verification"))]
    for _ in range(3):
        assert loop.align(messages)["reason"] == "verification_step"
        messages += [aligned(messages), m("manual_verification", '{"questions": []}'), m("user_input", "same"), plan(step(1, "manual_verification"))]
    answer = loop.align(messages)
    assert (answer["final_answer"], answer["reason"]) == ("process_completion", "guard_verification_repeat")


def ran(times, history=None):
    messages = list(history or [REQUEST, plan(step(1))])
    return messages + [m("agent_executor", "done") for _ in range(times)]


def test_twelve_agent_runs_ask_before_going_on_and_the_third_card_is_the_last():
    assert loop.align(ran(11))["reason"] == "next_step"
    messages = ran(12)
    for cards in range(3):
        answer = loop.align(messages)
        assert (answer["final_answer"], answer["reason"]) == ("manual_verification", "guard_budget")
        messages = card(messages) + [ANSWERED, plan(step(1))]
        assert loop.agent_runs(messages) == 0 and loop.budget_cards(messages) == cards + 1
        messages = ran(12, messages)
    answer = loop.align(messages)
    assert (answer["final_answer"], answer["reason"]) == ("process_completion", "guard_budget")


def test_counts_ignore_everything_before_the_last_request():
    messages = card(tried(3, card(ran(12)))) + [REQUEST, plan(step(1))]
    assert loop.agent_runs(messages) == loop.budget_cards(messages) == 0
    assert loop.step_tries(messages, step(1)) == loop.step_cards(messages, step(1)) == 0
    assert loop.verification_tries(messages, step(1)) == 0


def test_a_guard_card_is_a_form_with_explicit_options():
    budget = loop.guard_form(ran(12) + [aligned(ran(12))])
    assert budget["needs_input"] and budget["guard"] == "budget" and "guard_step" not in budget and budget["assumptions"] == []
    assert "12 agent steps" in budget["intro"] and "1 are still pending" in budget["intro"]
    [question] = budget["questions"]
    assert question["type"] == "choice" and question["default"] == "stop" and question["required"]
    assert [o["value"] for o in question["options"]] == ["continue", "stop"]
    repeat = loop.guard_form(tried(3) + [aligned(tried(3))])
    assert repeat["guard"] == "step_repeat" and repeat["guard_step"] == 1 and "Step 1 (lead_finder) has run 3 times" in repeat["intro"]
    assert repeat["questions"][0]["default"] == "skip" and [o["value"] for o in repeat["questions"][0]["options"]] == ["retry", "skip", "stop"]
    assert loop.guard_form([]) is None
    assert loop.guard_form([REQUEST, plan(step(1))]) is None
    verification = [REQUEST, plan(step(1, "manual_verification"))]
    assert loop.guard_form(verification + [aligned(verification)]) is None


def test_a_skipped_or_stopped_guard_card_wraps_up_and_any_other_answer_goes_to_the_planner():
    shown = card(ran(12))
    stop = m("user_form", "User verification answers:\n- Continue with the remaining steps?: Stop here and summarise")
    for reply in (m("user_form", loop.SKIPPED), stop):
        assert loop.next_speaker(shown + [reply], "user_form") == Decision("process_completion_agent")
        assert loop.end_reason(shown + [reply, m("process_completion_agent", "s")]) == "guard_declined"
    go_on = m("user_form", "User verification answers:\n- Continue with the remaining steps?: Continue")
    assert loop.next_speaker(shown + [go_on], "user_form") == Decision("planner_agent")


def test_a_guard_card_is_shown_even_after_a_skipped_question():
    ask = m("manual_verification", '{"questions": [{"id": "q"}]}')
    messages = APPROVED + [ask, m("user_form", loop.SKIPPED), plan(step(1))]
    shown = card(ran(12, messages))
    assert loop.next_speaker(shown, "manual_verification") == Decision("user_form")


def test_a_run_without_a_readable_plan_ends_as_a_guard():
    for messages in ([REQUEST], [REQUEST, m("planner_agent", "I cannot plan this")]):
        answer = loop.align(messages)
        assert (answer["final_answer"], answer["reason"]) == ("process_completion", "guard_no_plan")


def test_saved_ids_are_handed_to_the_next_agent():
    old = [REQUEST, m("agent_executor", "lead_list-aaaaaaaa"), REQUEST]
    said = m("agent_executor", "Saved lead_list-e08b8f59 and buyer_map-bbfdd388; see lead_list-e08b8f59, enriched_contacts-16c09888, run-123.")
    messages = old + [plan(step(1, status="completed"), step(2, "buyer_finder", task="Map lead_list-e08b8f59")), said]
    assert loop.saved(messages) == ["lead_list-e08b8f59", "buyer_map-bbfdd388", "enriched_contacts-16c09888"]
    [assigned] = loop.route(messages)["task_assignments"]
    assert assigned["task"] == "Map lead_list-e08b8f59" and assigned["inputs"] == ["buyer_map-bbfdd388", "enriched_contacts-16c09888"]
    tools = [{"function": {"name": "buyer_finder", "parameters": {"properties": {"query": {}}}}}]
    [call] = loop.direct_calls([m("agent_router", json.dumps(loop.route(messages)))], tools)
    assert json.loads(call["function"]["arguments"])["query"] == ("Map lead_list-e08b8f59\n\nSaved earlier in this task: "
                                                                 "buyer_map-bbfdd388, enriched_contacts-16c09888")
    assert "inputs" not in loop.route([REQUEST, plan(step(1))])["task_assignments"][0]


def test_mid_run_answers_update_the_plan_before_anything_else_runs():
    ask = m("manual_verification", '{"questions": [{"id": "q"}]}')
    for reply in (m("user_form", loop.SKIPPED), ANSWERED):
        assert loop.next_speaker(APPROVED + [ask, reply], "user_form") == Decision("planner_agent")
        assert loop.next_speaker(APPROVED + [ask, reply, plan(step(1))], "planner_agent") == Decision("agent_aligner")
    typed = APPROVED + [m("user_input", "use Austin")]
    assert loop.next_speaker(typed, "user_input") == Decision("planner_agent")
    assert loop.next_speaker(typed + [plan(step(1))], "planner_agent") == Decision("agent_aligner")


def test_intake_answers_go_to_the_planner_and_its_plan_is_approved():
    form = m("clarifier", '{"needs_input": true, "questions": [{"id": "q"}]}')
    assert loop.next_speaker([REQUEST, JUDGE, form], "clarifier") == Decision("user_form")
    messages = [REQUEST, JUDGE, form, ANSWERED]
    assert loop.next_speaker(messages, "user_form") == Decision("planner_agent")
    assert loop.next_speaker(messages + [plan(step(1))], "planner_agent") == Decision("get_user_acceptance")
    changed = [REQUEST, plan(step(1)), m("get_user_acceptance", "only 10"), plan(step(1))]
    assert loop.next_speaker(changed, "planner_agent") == Decision("get_user_acceptance")


def test_the_judge_and_aligner_are_read_by_their_field():
    def judge(content):
        return loop.next_speaker([REQUEST, m("judge_question", content)], "judge_question").speaker

    assert judge('{"classification": "conversation", "reasoning": "not task_oriented"}') == "conversation_agent"
    assert judge('{"classification": "task_oriented", "reasoning": "not conversation"}') == "clarifier"
    assert judge("task_oriented") == "clarifier" and judge("conversation") == "conversation_agent"
    for silent in (None, "hello", "{}", '{"classification": "other"}'):
        assert judge(silent) == "conversation_agent", silent
    assert judge('{"classification": "other", "reasoning": "task_oriented"}') == "clarifier"

    def aligner(content):
        return loop.next_speaker(APPROVED + [m("agent_aligner", content)], "agent_aligner")

    def answer(final, **extra):
        return json.dumps({"steps": [{"thought": "not agent_router"}], "final_answer": final, **extra})

    assert aligner(answer("process_completion")).speaker == "process_completion_agent"
    assert aligner(answer("manual_verification")).speaker == "manual_verification"
    assert aligner(answer("agent_router")).speaker == "agent_router"
    assert aligner(answer("planner_agent", note="fix it")) == Decision("planner_agent", "fix it")
    assert aligner(answer("Planner_Agent")) == Decision("planner_agent")
    assert aligner(answer("something_else")).speaker == "agent_router"
    assert aligner("go to process_completion").speaker == "process_completion_agent"
    assert aligner(None).speaker == "agent_router"


def test_a_completed_plan_with_pending_steps_is_questioned_once_then_wrapped_up():
    claim = plan(step(1), overall="completed")
    messages = APPROVED + [m("agent_executor", "done"), claim]
    assert loop.next_speaker(messages, "planner_agent") == Decision("planner_agent", loop.SETTLE_NOTE)
    note = m(loop.NOTE, loop.SETTLE_NOTE)
    assert loop.next_speaker(messages + [note, claim], "planner_agent") == Decision("process_completion_agent")
    assert loop.next_speaker(messages + [note, plan(step(1))], "planner_agent") == Decision("agent_aligner")
    first = [REQUEST, JUDGE, CLARIFIER, claim, note, plan(step(1))]
    assert loop.next_speaker(first, "planner_agent") == Decision("get_user_acceptance")


def test_an_unregistered_agent_goes_back_to_the_planner_once_then_ends_the_run():
    messages = APPROVED + [plan(step(1, "ghost"))]
    registered = frozenset({"lead_finder"})
    answer = loop.align(messages, registered)
    assert (answer["final_answer"], answer["reason"], answer["step"]) == ("planner_agent", "unknown_agent", 1) and "ghost" in answer["note"]
    messages.append(aligned(messages, registered))
    assert loop.next_speaker(messages, "agent_aligner") == Decision("planner_agent", answer["note"])
    messages += [m(loop.NOTE, answer["note"]), plan(step(1, "ghost"))]
    assert loop.next_speaker(messages, "planner_agent") == Decision("agent_aligner")
    again = loop.align(messages, registered)
    assert (again["final_answer"], again["reason"]) == ("process_completion", "guard_unknown_agent")
    assert loop.align(messages)["reason"] == "next_step"


def test_the_router_hands_on_to_the_caller_verification_or_the_wrap_up():
    def after(*assignments):
        return loop.next_speaker(APPROVED + [m("agent_router", json.dumps({"task_assignments": list(assignments)}))], "agent_router").speaker

    assert after() == "process_completion_agent"
    assert after({"capability": "manual_verification"}) == "manual_verification"
    assert after({"capability": "lead_finder"}) == "agent_caller"
    assert loop.next_speaker(APPROVED + [m("manual_verification", '{"questions": []}')], "manual_verification").speaker == "user_input"


def test_a_run_ends_with_a_reason():
    wrap = m("process_completion_agent", "summary")
    assert loop.end_reason(APPROVED, error="boom") == "error"
    assert loop.end_reason(APPROVED, stopped=True) == "stopped"
    assert loop.end_reason(APPROVED + [plan(step(1, status="completed")), wrap]) == "summary"
    over = ran(12)
    for _ in range(3):
        over = ran(12, card(over) + [ANSWERED, plan(step(1))])
    assert loop.end_reason(over + [aligned(over), wrap]) == "guard_budget"
    # a card the user answered did not end the run
    assert loop.end_reason(card(ran(12)) + [ANSWERED, plan(step(1, status="completed")), wrap]) == "summary"
    assert loop.end_reason([REQUEST, m("conversation_agent", "hi")]) == "answered"
    assert loop.end_reason([REQUEST, m("get_user_acceptance", "terminate")]) == "declined"
    assert loop.end_reason([REQUEST, plan(step(1))]) == "ended_at:planner_agent"


def test_the_stops_without_an_aligner_answer_are_named():
    wrap = m("process_completion_agent", "summary")
    assert loop.end_reason(APPROVED + [wrap]) == "guard_same_plan_answer"  # nothing but a plan answer led to it
    assert loop.end_reason(APPROVED + [m("manual_verification", "{}"), wrap]) == "guard_asked_after_skip"
    assert loop.end_reason(APPROVED + [routed(), wrap]) == "guard_nothing_assigned"


def test_a_whole_run():
    messages = [REQUEST]

    def turn(speaker, content=None, **extra):
        assert loop.next_speaker(messages, messages[-1]["name"]) == Decision(speaker)
        messages.append({**m(speaker, content), **extra})

    turn("judge_question", JUDGE["content"])
    turn("clarifier", CLARIFIER["content"])
    turn("planner_agent", plan(step(1))["content"])
    turn("get_user_acceptance", "yes")
    turn("agent_aligner", json.dumps(loop.align(messages + [], {"lead_finder"})))
    turn("agent_router", json.dumps(loop.route(messages)))
    turn("agent_caller", None, tool_calls=loop.direct_calls(messages, [{"function": {"name": "lead_finder", "parameters": {"properties": {"query": {}}}}}]))
    turn("agent_executor", "10 leads")
    turn("planner_agent", plan(step(1, status="completed"))["content"])
    turn("process_completion_agent", "Found 10 leads.")
    assert messages[-4]["tool_calls"][0]["function"]["name"] == "lead_finder"
    assert loop.end_reason(messages) == "summary"

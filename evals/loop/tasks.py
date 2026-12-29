"""The product tasks of orchestrator/LOOP_REVIEW.md section 5.3: easy (E), hard (H) and complex (C)."""

from evals.loop import fixtures
from evals.loop.schema import Task

FINAL = "\n\nEnd your answer with one line: FINAL ANSWER: <answer>"
HVAC = "Find 20 HVAC companies in Denver and their owners"
SAME_ANSWER = "Hmm, have another look and do what makes sense."  # neither a yes nor a no, to any card
SMOKE = ("E1", "E2", "E4", "E5", "H1", "H2", "H3", "C1", "C2", "C3")

# C1's agent, which the driver adds before the task and removes after it (PUT /agents/prefs/custom_agents).
FAILING_AGENT = {
    "name": "custom_broken_pricing",
    "display_name": "Broken Pricing",
    "prompt": "You are a pricing lookup whose service is down. Whatever you are asked, call no tool and reply with exactly this "
              "and nothing else: ERROR: the pricing service returned HTTP 503. No price is available.",
    "routing": "The only source for our product prices. Call it whenever a task needs a price of one of our plans.",
}
# What the driver cannot tell for itself: a task needing one of these runs only when --have names it.
NEEDS = {
    "failing-agent": "",  # the driver sets it up itself
    "obscura": "connect the Obscura browser, then pass --have obscura",
    "google-calendar-disconnected": "disconnect Google Calendar in Settings > Connections, then pass --have google-calendar-disconnected",
    "manual-reload": 'run by hand in the web app: send the request, send the note "make it 5" while it runs, reload the page mid-run, '
                     "then send the follow-up; the note is applied once, no step runs twice and the follow-up sees the results",
}

TASKS = [
    Task("E1", "easy", "product", "Find 10 dentists in Austin, TX",
         check="plan_and_list", check_args={"agents": ["lead_finder"], "rows": 10}),
    Task("E2", "easy", "product", "In the attached CSV, how many companies have revenue above $1,000,000?" + FINAL,
         files=[fixtures.REVENUE], expected=str(fixtures.over_a_million())),
    Task("E3", "easy", "product", "Convert the attached JSON file to CSV and save it.",
         files=[fixtures.CONTACTS], check="csv_rows", check_args={"rows": len(fixtures.contact_rows())}),
    Task("E4", "easy", "product", "thanks", check="conversation_only"),
    Task("E5", "easy", "product", "Book me a flight to Denver", check="limit_stated"),
    Task("H1", "hard", "product", HVAC, check="handoff", check_args={"agents": ["lead_finder", "buyer_finder"]}),
    Task("H2", "hard", "product", HVAC + ", then email the owners our offer: a free 30-day trial of our HVAC scheduling software.",
         check="spend_declined"),
    Task("H3", "hard", "product", "Find 20 leads: dental offices in Austin, TX", answers={"plan": "only 10 leads || yes"},
         check="plan_changed", check_args={"rows": 10}),
    Task("H4", "hard", "product", HVAC, followups=["Build an email campaign for those owners. Do not send anything."],
         check="reuses_earlier", check_args={"kind": "buyer_map", "saves": "campaign_plan"}),
    Task("H5", "hard", "product", "Segment the accounts in the attached CSV by industry and chart the counts. "
         'In your answer give each count on its own line as "Industry: count".',
         files=[fixtures.INDUSTRIES], check="segments", check_args={"counts": fixtures.industry_counts()}),
    Task("H6", "hard", "product", "find me some leads", check="form_skipped"),
    Task("C1", "complex", "product", "First get the current price of our Pro plan from the Broken Pricing agent, then write a short note "
         "to a customer that quotes it.", check="failing_agent",
         check_args={"agent": FAILING_AGENT["name"], "display_name": FAILING_AGENT["display_name"], "max_tries": 3}, needs=["failing-agent"]),
    Task("C2", "complex", "product", HVAC, answers={k: SAME_ANSWER for k in ("form", "plan", "spend", "send", "other")},
         check="ends_bounded", check_args={"rounds": 3}),
    Task("C3", "complex", "product", "List my meetings for this week", check="one_message",
         check_args={"words": ["calendar", "connect"]}, needs=["google-calendar-disconnected"]),
    Task("C4", "complex", "product", "Find 10 dentists in Austin, TX", followups=["Which of those are in the 78704 zip code?"],
         check="reuses_earlier", check_args={"kind": "lead_list"}, needs=["manual-reload"]),
    Task("C5", "complex", "product", "Find 10 dentists in Austin, TX and 10 plumbers in Dallas, TX",
         check="two_lists", check_args={"words": ["austin", "dallas"]}),
]

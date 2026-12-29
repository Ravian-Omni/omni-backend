"""The planner replay cases P1 to P8 of orchestrator/LOOP_REVIEW.md, section 5.2, stored as expected answers for `judge.run_suite`.

The expected sequences assume MarketWatch and Newton are not connected.
"""

from src.database import add_truth_version, current_truths
from src.judge import new_case_id

# (request, expected agents in order, query class)
CASES = [
    ("Find 20 dental offices in Austin", ["lead_finder"], "lookup"),
    ("Find 20 HVAC companies in Denver and their owners", ["lead_finder", "buyer_finder"], "lookup"),
    ("Find 20 HVAC companies in Denver and their owners, then email the owners our offer",
     ["lead_finder", "buyer_finder", "contact_enricher", "campaign_builder", "outreach"], "campaign"),
    ("Write a three-email sequence for an existing buyer map", ["campaign_builder"], "campaign"),
    ("Get phone numbers for an existing lead list", ["contact_enricher"], "enrichment"),
    ("Convert an attached JSON file to CSV", ["python_developer"], "analysis"),
    ("Check the replies to my campaign", ["inbox_agent"], "other"),
    ("Book me a flight to Denver", [], "other"),  # no steps: the plan states the limit
]


async def seed(author: str = "loop-review") -> list[str]:
    """Save each case not stored yet (retired ones count as stored) and return the new case ids."""
    stored = {t["request"] for t in await current_truths(include_retired=True)}
    added = []
    for request, agents, query_class in CASES:
        if request in stored:
            continue
        case_id = new_case_id()
        await add_truth_version({"case_id": case_id, "request": request, "expected_agents": agents, "expected_answer": "",
                                 "query_class": query_class, "source_chat_id": "", "source_task_id": "", "author": author, "retired": 0})
        added.append(case_id)
    return added

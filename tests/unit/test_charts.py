"""A chart of a saved list is counted by the tool, row by row, so no state goes missing and no number is typed by a model."""

import pytest

from src.agent_runtime.tools import viz
from tests.unit.test_artifact_library import call, chat, save  # noqa: F401 - the chat fixture

COMPANIES = [
    {"company": "A", "state": "Texas", "email": "hi@a.com", "employees": 10, "band": "10-19"},
    {"company": "B", "state": "Ohio", "email": "not returned", "employees": 5, "band": "5-9"},
    {"company": "C", "state": "Texas ", "email": "none", "employees": None, "band": "100+"},
    {"company": "D", "state": "", "email": "d@d.com", "employees": 7, "band": "5-9"},
    {"company": "E", "state": "Ohio", "email": "", "employees": 6, "band": "5-9"},
    {"company": "F", "state": "Texas", "email": "not published; try info@f.com", "employees": 12, "band": "10-19"},
    {"company": "G", "state": "Arizona", "email": None, "employees": 3, "band": "1-4"},
]


@pytest.fixture
def ctx(chat):  # noqa: F811
    return chat("ann", "a1", "Alpha")


def chart(ctx, **args):
    return call(ctx, "save_chart", {"title": "Leads", "chart_type": "bar", "x_key": "state", "series": ["count"], **args}, viz)


def points(result, *keys):
    return [tuple(p[k] for k in keys) for p in result["data"]]


def test_every_row_of_the_list_is_counted(ctx):
    leads = save(ctx, rows=COMPANIES)["artifact_id"]
    failed, made = chart(ctx, from_list=leads, series=[{"key": "count", "label": "Companies"}, {"key": "email", "label": "With an email", "filled": True}])
    # largest first, a row without a state is kept and comes last; words such as "not returned" are no email
    assert not failed and points(made, "state", "count", "email") == [("Texas", 3, 2), ("Ohio", 2, 0), ("Arizona", 1, 0), ("Not given", 1, 1)]
    assert made["points"] == 4 and made["rows_counted"] == 7

    saved = call(ctx, "read_artifact", {"artifact_id": made["artifact_id"]})[1]
    assert [r["count"] for r in saved["rows"]] == [3, 2, 1, 1] and saved["columns"] == ["state", "count", "email"]
    assert [s["label"] for s in saved["meta"]["chart"]["series"]] == ["Companies", "With an email"]
    assert call(ctx, "list_artifacts", {"kind": "chart"})[1]["artifacts"][0]["source"] == leads  # says which list it counted

    assert points(chart(ctx, from_list=leads, series=["count", "count"])[1], "count") == [(3,), (2,), (1,), (1,)]  # named twice, counted once

    # a wrong chart is put right in place, and numbers sent along with the list are not used
    again = chart(ctx, from_list=leads, artifact_id=made["artifact_id"], data=[{"state": "Texas", "count": 99}])[1]
    assert again["artifact_id"] == made["artifact_id"] and points(again, "count") == [(3,), (2,), (1,), (1,)]


def test_bands_keep_their_order_and_number_columns_are_added_up(ctx):
    leads = save(ctx, rows=COMPANIES)["artifact_id"]
    assert points(chart(ctx, from_list=leads, x_key="band", series=["count", "employees"])[1], "band", "count", "employees") == [
        ("1-4", 1, 3), ("5-9", 3, 18), ("10-19", 2, 22), ("100+", 1, 0),
    ]


def test_filled_means_the_row_really_has_it(ctx):
    rows = [
        {"city": "Austin", "has_email": True, "route": "office@a.com", "website": "a.com"},
        {"city": "Austin", "has_email": False, "route": "web form", "website": "Not available in preview"},
        {"city": "Austin", "has_email": True, "route": "—", "website": "N/A"},
    ]
    leads = save(ctx, rows=rows)["artifact_id"]
    series = [{"key": k, "filled": True} for k in ("has_email", "route", "website")]
    assert points(chart(ctx, from_list=leads, x_key="city", series=series)[1], "has_email", "route", "website") == [(2, 2, 1)]


def test_a_saved_table_is_drawn_as_it_is(ctx):
    rows = [{"month": m, "count": n, "rate": r} for m, n, r in (("March", 4, 0.1), ("April", 9, 0.35), ("May", 0, 0))]
    table = save(ctx, kind="analysis", rows=rows)["artifact_id"]
    made = chart(ctx, from_list=table, chart_type="line", x_key="month", series=["count", "rate"])[1]
    assert points(made, "month", "count", "rate") == [("March", 4, 0.1), ("April", 9, 0.35), ("May", 0, 0)]  # its own order, its own count column


def test_what_cannot_be_counted_is_said_not_guessed(ctx, chat):  # noqa: F811
    leads = save(ctx, rows=COMPANIES)["artifact_id"]
    for args, says in (
        ({"x_key": "region"}, "Not in the list: region. Its columns: band, company, email, employees, state"),
        ({"series": ["leads"]}, "Not in the list: leads"),
        ({"series": ["email"]}, "filled"),  # addresses do not add up
        ({"series": [{"key": "state", "filled": True}]}, "count"),
        ({"from_list": "lead_list-00000000"}, "No artifact"),
        ({"from_list": save(ctx, rows=[])["artifact_id"]}, "from_list"),
        ({"from_list": None}, "from_list"),
    ):
        failed, message = chart(ctx, **{"from_list": leads, **args})
        assert failed and says in message, (args, message)
    assert chart(chat("bob", "b1", "Bobs"), from_list=leads)[0]  # another person's list stays closed


def test_the_chart_credits_where_the_list_came_from(ctx, chat):  # noqa: F811
    ctx.data_sources.add("Data Axle")
    leads = save(ctx, rows=COMPANIES)["artifact_id"]
    other = chat("ann", "a2", "Beta")  # the same person's next chat, which never read the list itself
    made = chart(other, from_list=leads)[1]
    assert call(other, "read_artifact", {"artifact_id": made["artifact_id"]})[1]["meta"]["data_sources"] == ["Data Axle"]


def test_numbers_that_are_not_a_list_are_still_given_as_data(ctx):
    failed, made = chart(ctx, x_key="step", series=["reply_rate"], data=[{"step": 2, "reply_rate": 0.1}, {"step": 1, "reply_rate": 0.3}])
    assert not failed and set(made) == {"artifact_id", "points", "chart_type"}
    assert [r["step"] for r in call(ctx, "read_artifact", {"artifact_id": made["artifact_id"]})[1]["rows"]] == [2, 1]


def test_the_model_is_told_all_of_it(ctx):
    tool = next(t for t in viz.build(ctx) if t.name == "save_chart")
    assert "from_list" in tool.description and len(tool.description) <= 1024  # the runner cuts the rest off
    assert "data" not in tool.input_schema["required"]

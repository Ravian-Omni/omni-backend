"""Visual artifacts: charts and maps the UI renders as interactive components.

A chart is an artifact of kind ``chart`` whose rows are the data points and
whose ``meta.chart`` holds the spec (chart type, x key, series). A map is an
artifact of kind ``map`` whose rows are the located points and whose
``meta.map`` holds the display hints. Both download as CSV/Excel like any
other artifact and are rebuilt from history after a refresh.

A chart of a saved list is counted here (``from_list``): a model that types the
counts itself can leave a state out or be one off.
"""

import re
from typing import Any

from src.agent_runtime.geo import locate_points, normalize_state
from src.agent_runtime.tools import artifacts
from src.agent_runtime.tools.context import ToolContext

CHART_TYPES = ("bar", "horizontal_bar", "stacked_bar", "line", "area", "pie", "scatter")
VALUE_FORMATS = ("number", "currency", "percent")
MAX_CHART_POINTS = 2000
MAX_POINTS_RETURNED = 60  # of a counted list, for the model to quote
MAX_MAP_POINTS = 2000
NOT_GIVEN = "Not given"
# how agents write that a value is missing: "", "-", "not returned", "None", "N/A - ..."
_NO_VALUE = re.compile(r"\W*$|(not?|none|n/?a|unknown|unresolved|pending|missing)\b", re.I)
_LEADING_NUMBER = re.compile(r"\d[\d,]*(\.\d+)?")


def _series_list(raw: Any) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for s in raw or []:
        if isinstance(s, str):
            out.append({"key": s, "label": s})
        elif isinstance(s, dict) and s.get("key"):
            out.append({"key": str(s["key"]), "label": str(s.get("label") or s["key"]), **{k: s[k] for k in ("color", "filled") if s.get(k)}})
    return out


def _filled(column: str, values: list[Any]) -> list[bool]:
    """Which values of a column are really there: an address in an email column, elsewhere anything but words such as "not returned"."""
    texts = [str(v or "") for v in values]
    if "email" in column.lower() and any("@" in t for t in texts):
        return ["@" in t for t in texts]
    return [not _NO_VALUE.match(t) for t in texts]


def _count(rows: list[dict], x_key: str, series: list[dict], chart_type: Any) -> list[dict[str, Any]]:
    """A saved list as chart points, one per value of x_key: its rows counted, a number column added up, or the rows that have a column filled."""
    if not rows:
        return []
    keys = [s["key"] for s in series]
    columns = {k for r in rows for k in r if k != "_id"}
    unknown = [k for k in (x_key, *(k for k in keys if k != "count")) if k not in columns]
    if unknown:
        raise ValueError(f"Not in the list: {', '.join(unknown)}. Its columns: {', '.join(sorted(columns))}. The number of rows is 'count'")
    if x_key in keys:
        raise ValueError(f"{x_key} is the x_key: use 'count' as the series for the number of rows")
    amounts: dict[str, list] = {}
    for s in series:
        key, values = s["key"], [r.get(s["key"]) for r in rows]
        if key not in columns:
            amounts[key] = [1] * len(rows)
        elif s.get("filled"):
            amounts[key] = _filled(key, values)
        elif any(there and not isinstance(v, (int, float)) for v, there in zip(values, _filled(key, values))):
            raise ValueError(f"{key} is not a number column: give it filled: true to count the rows that have it")
        else:
            amounts[key] = [v if isinstance(v, (int, float)) else 0 for v in values]
    points: dict[str, dict[str, Any]] = {}
    for i, r in enumerate(rows):
        value = r.get(x_key)
        x = str("" if value is None else value).strip() or NOT_GIVEN
        point = points.setdefault(x, {x_key: value if type(value) in (int, float) else x, **dict.fromkeys(keys, 0)})
        for k, column in amounts.items():
            point[k] += column[i]
    if len(points) == len(rows):  # one row per value: a table someone already worked out, drawn in its own order
        return list(points.values())
    names = [x for x in points if x != NOT_GIVEN]
    if all(map(_LEADING_NUMBER.match, names)):  # scores, dates and bands such as 5-9
        names.sort(key=lambda x: (float(_LEADING_NUMBER.match(x)[0].replace(",", "")), x))
    elif chart_type not in ("line", "area"):  # months by name stay in the list's order
        names.sort(key=lambda x: -points[x][keys[0]])
    return [points[x] for x in (*names, NOT_GIVEN) if x in points]


def build(ctx: ToolContext):
    from claude_agent_sdk import tool

    _text, _error = artifacts._text, artifacts._error

    @tool(
        "save_chart",
        "Save a chart the user sees as an interactive visualization (bar, horizontal_bar, stacked_bar, line, "
        "area, pie or scatter). To chart a saved list (leads by state or by industry, how many have an email) pass its "
        "id as from_list: the tool counts every row and returns the numbers, so never count rows yourself. Other "
        "numbers go in data, a list of objects. x_key names the category/x field; series lists the "
        "numeric fields to plot (for pie: one series holding the slice values). Use it whenever a comparison, "
        "distribution, trend or breakdown would be clearer as a picture than as a table. Returns the artifact id.",
        {
            "type": "object",
            "properties": {
                "title": {"type": "string"},
                "chart_type": {"type": "string", "enum": list(CHART_TYPES)},
                "data": {"type": "array", "items": {"type": "object"}, "description": "Data points, one object per x value (or per point for scatter). Leave it out with from_list"},
                "from_list": {"type": "string", "description": "Id of the saved list to chart: its rows are counted per value of its x_key column"},
                "x_key": {"type": "string", "description": "Field used for the x axis / category / pie slice name"},
                "series": {
                    "type": "array",
                    "items": {"anyOf": [{"type": "string"}, {"type": "object", "properties": {"key": {"type": "string"}, "label": {"type": "string"}, "color": {"type": "string"}, "filled": {"type": "boolean"}}, "required": ["key"]}]},
                    "description": "Numeric fields to plot, as keys or {key,label,color}. With from_list: 'count' is the number of rows, a number column of the list is added up, "
                                   "and {key,label,filled: true} counts the rows that have that column, e.g. an email",
                },
                "x_label": {"type": "string"},
                "y_label": {"type": "string"},
                "value_format": {"type": "string", "enum": list(VALUE_FORMATS), "description": "How to format values on axes and tooltips"},
                "description": {"type": "string", "description": "One sentence on what the chart shows, shown under the title"},
                "source": {"type": "string", "description": "Where the numbers came from (artifact id, dataset, query)"},
                "artifact_id": {"type": "string", "description": "Existing chart artifact to replace"},
            },
            "required": ["title", "chart_type", "x_key", "series"],
        },
    )
    async def save_chart(args: dict) -> dict:
        x_key = str(args.get("x_key") or "")
        series = _series_list(args.get("series"))
        if not series:
            return _error("series must name at least one numeric field")
        data, counted = args.get("data") or [], {}
        if args.get("from_list"):
            try:
                saved, _ = await artifacts.find(ctx, str(args["from_list"]))
                data = _count(saved["rows"], x_key, series, args.get("chart_type"))
            except (FileNotFoundError, ValueError) as e:
                return _error(str(e))
            ctx.data_sources.update((saved.get("meta") or {}).get("data_sources", []))  # the chart credits the list's source
            counted = {"rows_counted": len(saved["rows"]), "data": data[:MAX_POINTS_RETURNED]}
        if not isinstance(data, list) or not data or any(not isinstance(r, dict) for r in data):
            return _error("Give data, a non-empty list of objects, or from_list, the id of a saved list that has rows")
        if len(data) > MAX_CHART_POINTS:
            return _error(f"Too many data points ({len(data)}); aggregate to at most {MAX_CHART_POINTS}")
        chart_type = args.get("chart_type")
        if chart_type not in CHART_TYPES:
            return _error(f"chart_type must be one of {', '.join(CHART_TYPES)}")
        keys = {k for r in data for k in r}
        missing = [k for k in [x_key, *(s["key"] for s in series)] if k not in keys]
        if missing:
            return _error(f"Fields not present in data: {', '.join(missing)}. Available: {', '.join(sorted(keys))}")
        spec = {
            "chart_type": chart_type,
            "x_key": x_key,
            "series": series,
            "x_label": args.get("x_label") or "",
            "y_label": args.get("y_label") or "",
            "value_format": args.get("value_format") if args.get("value_format") in VALUE_FORMATS else "number",
            "description": args.get("description") or "",
        }
        columns = [x_key, *[s["key"] for s in series], *[k for k in keys if k != x_key and k not in {s["key"] for s in series}]]
        record = await artifacts.write(
            ctx, "chart", args["title"], [dict(r) for r in data], columns, args.get("source") or args.get("from_list") or "",
            artifact_id=args.get("artifact_id"), meta={"chart": spec},
        )
        return _text({"artifact_id": record["id"], "points": record["row_count"], "chart_type": chart_type, **counted})

    @tool(
        "save_map",
        "Save a map the user sees as an interactive component. points is a list of objects with a label and "
        "either lat/lng or city/state (US city names are geocoded, unknown cities fall back to the state centre). "
        "Optional per point: value (marker size), group (marker colour), and any other fields shown in the popup. "
        "Use it for anything geographic: where the leads are, territory coverage, contacts by region. Returns the artifact id.",
        {
            "type": "object",
            "properties": {
                "title": {"type": "string"},
                "points": {"type": "array", "items": {"type": "object"}, "description": "One object per place: label, lat/lng or city/state, optional value and group"},
                "value_label": {"type": "string", "description": "What 'value' means, e.g. 'employees' or 'leads'"},
                "description": {"type": "string", "description": "One sentence on what the map shows"},
                "source": {"type": "string", "description": "Where the points came from (artifact id, search)"},
                "artifact_id": {"type": "string", "description": "Existing map artifact to replace"},
            },
            "required": ["title", "points"],
        },
    )
    async def save_map(args: dict) -> dict:
        points = args.get("points") or []
        if not isinstance(points, list) or not points or any(not isinstance(p, dict) for p in points):
            return _error("points must be a non-empty list of objects")
        if len(points) > MAX_MAP_POINTS:
            return _error(f"Too many points ({len(points)}); aggregate by city or state to at most {MAX_MAP_POINTS}")
        rows = [dict(p) for p in points]
        for r in rows:
            if r.get("state"):
                r["state"] = normalize_state(r["state"])
            r.setdefault("label", r.get("name") or r.get("masked_name") or r.get("city") or "")
        counts = await locate_points(rows)
        placed = [r for r in rows if r.get("lat") is not None]
        if not placed:
            return _error("None of the points could be placed: give lat/lng or a US city and state")
        groups = sorted({str(r["group"]) for r in rows if r.get("group") not in (None, "")})
        spec = {
            "value_label": args.get("value_label") or "",
            "description": args.get("description") or "",
            "groups": groups[:12],
            "placed": len(placed),
            "unplaced": len(rows) - len(placed),
            "geo_sources": counts,
            "center": [sum(r["lat"] for r in placed) / len(placed), sum(r["lng"] for r in placed) / len(placed)],
        }
        fixed = ["label", "city", "state", "value", "group", "lat", "lng", "geo_source"]
        columns = [c for c in fixed if any(c in r for r in rows)] + [k for k in {k for r in rows for k in r} if k not in fixed]
        record = await artifacts.write(
            ctx, "map", args["title"], rows, columns, args.get("source", ""),
            artifact_id=args.get("artifact_id"), meta={"map": spec},
        )
        return _text({"artifact_id": record["id"], "points": len(rows), "placed": len(placed), "geo_sources": counts})

    return [save_chart, save_map]

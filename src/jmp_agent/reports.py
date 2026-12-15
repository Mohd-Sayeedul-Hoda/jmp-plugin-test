"""jmp_report_v1: validate a report request and build its JSL from fixed templates.

The agent never sends JSL. It sends a small JSON description; validate() checks it
strictly against the table's structure (report and chart known, columns exist, types
fit, no unknown fields) and build_jsl() writes the script. Every column name and
title goes into the script through jsl_str (via col_ref), never any other way.

The script opens a normal, interactive JMP window and sets tymResult to its title.

Unverified in JMP (the first JMP run and Diagnostics tell): Show Control Panel, the
Graph Builder element names and Legend arguments, the Summary Statistic strings,
Line Of Fit, Column( dt, "name" ) inside Variables (see jsl.col_ref), the title
messages, and By returning a list of platforms. The golden tests in
tests/unit/test_reports.py pin what is sent.
"""

from __future__ import annotations

from typing import Any

from jmp_agent.jsl import col_ref, jsl_str, table_ref
from jmp_agent.protocol import BAD_REQUEST, COLUMN_NOT_FOUND, AgentError
from jmp_agent.table import CHARACTER, NUMERIC, Table

REPORT_SCHEMA = "jmp_report_v1"
REPORTS = ("graph_builder", "distribution")
CHARTS = ("scatter", "line", "bar", "box", "histogram", "smoother", "line_fit")
SUMMARIES = ("mean", "sum", "n", "median")
MAX_TITLE = 200
MAX_DIST_COLUMNS = 20
SHOW_CONTROL_PANEL = 0  # 1 = charts open with Graph Builder's drag-and-drop panel shown
GB_SIZE = (720, 520)

# field -> required, like ops.OP_FIELDS. Compared with the manifest by a test.
COMMON_FIELDS: dict[str, bool] = {"schema": True, "report": True, "table": False, "title": False}
REPORT_FIELDS: dict[str, dict[str, bool]] = {
    "graph_builder": {
        "chart": True, "x": True, "y": False, "color": False, "overlay": False,
        "group_x": False, "group_y": False, "wrap": False, "summary": False,
    },
    "distribution": {"columns": True, "by": False, "stack": False},
}

GB_ROLES = ("x", "y", "color", "overlay", "group_x", "group_y", "wrap")
_GB_ROLE_JSL = {
    "x": "X", "y": "Y", "color": "Color", "overlay": "Overlay",
    "group_x": "Group X", "group_y": "Group Y", "wrap": "Wrap",
}
Y_REQUIRED = ("scatter", "line", "box", "smoother", "line_fit")
X_NUMERIC = ("scatter", "smoother", "line_fit", "histogram")
_SUMMARY_JSL = {"mean": "Mean", "sum": "Sum", "n": "N", "median": "Median"}


def _bad(message: str) -> AgentError:
    return AgentError(BAD_REQUEST, message)


def validate(payload: Any, table: Table) -> dict[str, Any]:
    """Check a request against the table. Returns a normalised spec (defaults filled in)."""
    if not isinstance(payload, dict):
        raise _bad("open_report payload must be a JSON object")
    if payload.get("schema") != REPORT_SCHEMA:
        raise _bad(f"schema must be {REPORT_SCHEMA}")
    report = payload.get("report")
    if report not in REPORTS:
        raise _bad(f"unknown report {report!r}; known: {', '.join(REPORTS)}")
    fields = {**COMMON_FIELDS, **REPORT_FIELDS[report]}
    unknown = set(payload) - set(fields)
    if unknown:
        raise _bad(f"{report}: unknown field(s) {', '.join(sorted(unknown))}; allowed: {', '.join(fields)}")
    spec: dict[str, Any] = {"schema": REPORT_SCHEMA, "report": report}
    title = payload.get("title")
    if title is not None:
        if not isinstance(title, str):
            raise _bad("title must be a string")
        if len(title) > MAX_TITLE:
            raise _bad(f"title is longer than {MAX_TITLE} characters")
        if title.strip():
            spec["title"] = title.strip()
    if report == "graph_builder":
        spec.update(_validate_gb(payload, table))
    else:
        spec.update(_validate_dist(payload, table))
    return spec


def _column(table: Table, field: str, value: Any) -> Any:
    if not isinstance(value, str) or not value.strip():
        raise _bad(f"{field} must be a column name")
    col = table.column(value)
    if col is None:
        raise AgentError(COLUMN_NOT_FOUND, f"no column named {value} (for {field})")
    return col


def _validate_gb(p: dict[str, Any], t: Table) -> dict[str, Any]:
    chart = p.get("chart")
    if chart not in CHARTS:
        raise _bad(f"unknown chart {chart!r}; known: {', '.join(CHARTS)}")
    if "x" not in p:
        raise _bad(f"{chart} needs x")
    if chart in Y_REQUIRED and p.get("y") is None:
        raise _bad(f"{chart} needs y")
    if chart == "histogram" and p.get("y") is not None:
        raise _bad("histogram takes x only; remove y (use bar or box for a y)")
    if p.get("wrap") is not None and p.get("group_x") is not None:
        raise _bad("wrap and group_x cannot be used together; pick one")

    spec: dict[str, Any] = {"chart": chart}
    for role in GB_ROLES:
        if p.get(role) is not None:
            spec[role] = _column(t, role, p[role]).name
    used = [spec[r] for r in GB_ROLES if r in spec]
    dupes = sorted({c for c in used if used.count(c) > 1})
    if dupes:
        roles = [r for r in GB_ROLES if spec.get(r) in dupes]
        raise _bad(f"{dupes[0]} is used for more than one role ({', '.join(roles)}); each role needs a different column")

    x = t.column(spec["x"])
    if chart in X_NUMERIC and x.data_type != NUMERIC:  # type: ignore[union-attr]
        raise _bad(f'{chart} needs a Numeric column for x; "{x.name}" is {x.data_type}')  # type: ignore[union-attr]
    if "y" in spec:
        y = t.column(spec["y"])
        if y.data_type != NUMERIC:  # type: ignore[union-attr]
            raise _bad(f'{chart} needs a Numeric column for y; "{y.name}" is {y.data_type}')  # type: ignore[union-attr]

    summary = p.get("summary")
    if summary is not None:
        if chart != "bar":
            raise _bad(f"summary applies to bar charts only, not {chart}")
        if summary not in SUMMARIES:
            raise _bad(f"unknown summary {summary!r}; known: {', '.join(SUMMARIES)}")
    if chart == "bar" and "y" in spec:
        spec["summary"] = summary or "mean"
    return spec


def _validate_dist(p: dict[str, Any], t: Table) -> dict[str, Any]:
    cols = p.get("columns")
    if not isinstance(cols, list) or not cols:
        raise _bad(f"distribution needs columns: a list of 1 to {MAX_DIST_COLUMNS} column names")
    if len(cols) > MAX_DIST_COLUMNS:
        raise _bad(f"distribution takes at most {MAX_DIST_COLUMNS} columns; got {len(cols)}")
    names = []
    for i, c in enumerate(cols):
        col = _column(t, f"columns[{i}]", c)
        if col.data_type not in (NUMERIC, CHARACTER):
            raise _bad(f'distribution needs Numeric or Character columns; "{col.name}" is {col.data_type}')
        names.append(col.name)
    if len(set(names)) != len(names):
        raise _bad("columns lists a column twice")
    spec: dict[str, Any] = {"columns": names, "stack": False}
    if p.get("by") is not None:
        by = _column(t, "by", p["by"]).name
        if by in names:
            raise _bad(f"{by} cannot be in both columns and by")
        spec["by"] = by
    stack = p.get("stack", False)
    if not isinstance(stack, bool):
        raise _bad("stack must be true or false")
    spec["stack"] = stack
    return spec


# ── JSL ───────────────────────────────────────────────────────────────────────


def _gb_element(spec: dict[str, Any]) -> str:
    chart = spec["chart"]
    if chart == "scatter":
        return "Points( X, Y, Legend( 1 ) )"
    if chart == "line":
        return "Line( X, Y, Legend( 1 ) ), Points( X, Y, Legend( 2 ) )"
    if chart == "bar":
        if "y" not in spec:
            return "Bar( X, Legend( 1 ) )"
        return f'Bar( X, Y, Legend( 1 ), Summary Statistic( "{_SUMMARY_JSL[spec["summary"]]}" ) )'
    if chart == "box":
        return "Box Plot( X, Y, Legend( 1 ) )"
    if chart == "histogram":
        return "Histogram( X, Legend( 1 ) )"
    if chart == "smoother":
        return "Points( X, Y, Legend( 1 ) ), Smoother( X, Y, Legend( 2 ) )"
    return "Points( X, Y, Legend( 1 ) ), Line Of Fit( X, Y, Legend( 2 ) )"


def _title_steps(var: str, title: str | None) -> list[str]:
    """Set the report's title and its window's title. A failure here never fails the report."""
    if not title:
        return []
    t = jsl_str(title)
    return [
        f"Try( ({var} << Report)[Outline Box( 1 )] << Set Title( {t} ) );",
        f"Try( (({var} << Report) << Top Parent) << Set Window Title( {t} ) );",
    ]


def _window_title(var: str) -> str:
    return f'tymResult = Try( (({var} << Report) << Top Parent) << Get Window Title, "" );'


def build_jsl(spec: dict[str, Any], table_name: str) -> str:
    """The JSL for a validated spec. Sets tymResult to the report window's title."""
    lines = [f"tymDt = {table_ref(table_name)};"]
    if spec["report"] == "graph_builder":
        roles = ", ".join(f"{_GB_ROLE_JSL[r]}( {col_ref(spec[r])} )" for r in GB_ROLES if r in spec)
        lines += [
            "tymGb = tymDt << Graph Builder(",
            f"    Size( {GB_SIZE[0]}, {GB_SIZE[1]} ),",
            f"    Show Control Panel( {SHOW_CONTROL_PANEL} ),",
            f"    Variables( {roles} ),",
            f"    Elements( {_gb_element(spec)} )",
            ");",
        ]
        lines += _title_steps("tymGb", spec.get("title"))
        lines.append(_window_title("tymGb"))
    else:
        args = [f"Stack( {1 if spec['stack'] else 0} )", "Y( " + ", ".join(col_ref(c) for c in spec["columns"]) + " )"]
        if "by" in spec:
            args.append(f"By( {col_ref(spec['by'])} )")
        lines += [
            f"tymDi = tymDt << Distribution( {', '.join(args)} );",
            "tymR = If( Is List( tymDi ), tymDi[1], tymDi );",  # By gives one platform per level
        ]
        lines += _title_steps("tymR", spec.get("title"))
        lines.append(_window_title("tymR"))
    return "\n".join(lines) + "\n"

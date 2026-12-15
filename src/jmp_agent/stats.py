"""summarize: per-column summary statistics, optionally by group. Pure Python.

The numbers go back to the agent; row values do not. Computed from the values of
the requested columns only.

Numeric columns: n (non-missing), n_missing, mean, std (sample, n-1; null when
n < 2), min, q1, median, q3, max. Quantiles use JMP's default definition: the value
at rank (n+1)p of the sorted values, linearly interpolated between neighbours and
clamped to [min, max].

Character columns: n, n_missing, n_levels, and top: up to 10 {"value", "count"},
by count descending, then value ascending.

Floats are rounded to 6 significant digits; NaN and inf become null.

Groups: rows are split by the group_by columns' values. Groups are listed in sorted
key order (numbers numerically, text by string order); a missing key value is its
own group, key null, sorted last. More than max_groups groups: the first
max_groups, with "truncated": true.
"""

from __future__ import annotations

import math
from typing import Any

from jmp_agent.protocol import BAD_REQUEST, COLUMN_NOT_FOUND, AgentError
from jmp_agent.table import CHARACTER, NUMERIC, Column, Table, is_missing

MAX_COLUMNS = 50
MAX_GROUP_BY = 2
MAX_GROUPS_LIMIT = 200
DEFAULT_MAX_GROUPS = 50
TOP_LEVELS = 10

SUMMARIZE_FIELDS: dict[str, bool] = {"columns": True, "group_by": False, "max_groups": False, "table": False}


def quantile(sorted_values: list[float], p: float) -> float:
    """JMP's default quantile: rank (n+1)p, interpolated, clamped to [min, max]."""
    n = len(sorted_values)
    if n == 0:
        raise ValueError("no values")
    r = (n + 1) * p
    if r <= 1:
        return sorted_values[0]
    if r >= n:
        return sorted_values[-1]
    lo = int(math.floor(r))
    frac = r - lo
    a, b = sorted_values[lo - 1], sorted_values[lo]
    return a + frac * (b - a)


def numeric_stats(values: list[Any]) -> dict[str, Any]:
    xs = sorted(float(v) for v in values if not is_missing(v))
    n = len(xs)
    out: dict[str, Any] = {"type": NUMERIC, "n": n, "n_missing": len(values) - n}
    if n == 0:
        out.update({k: None for k in ("mean", "std", "min", "q1", "median", "q3", "max")})
        return out
    mean = math.fsum(xs) / n
    std = math.sqrt(math.fsum((x - mean) ** 2 for x in xs) / (n - 1)) if n >= 2 else None
    out.update({
        "mean": _round(mean), "std": _round(std), "min": _round(xs[0]),
        "q1": _round(quantile(xs, 0.25)), "median": _round(quantile(xs, 0.5)),
        "q3": _round(quantile(xs, 0.75)), "max": _round(xs[-1]),
    })
    return out


def character_stats(values: list[Any]) -> dict[str, Any]:
    counts: dict[str, int] = {}
    for v in values:
        if not is_missing(v):
            counts[str(v)] = counts.get(str(v), 0) + 1
    n = sum(counts.values())
    top = sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))[:TOP_LEVELS]
    return {
        "type": CHARACTER, "n": n, "n_missing": len(values) - n, "n_levels": len(counts),
        "top": [{"value": v, "count": c} for v, c in top],
    }


def summarize(
    table: Table, columns: list[str], group_by: list[str] | None = None, max_groups: int = DEFAULT_MAX_GROUPS,
) -> dict[str, Any]:
    group_by = list(group_by or [])
    if not columns:
        raise AgentError(BAD_REQUEST, "columns is required: 1 to 50 column names")
    if len(columns) > MAX_COLUMNS:
        raise AgentError(BAD_REQUEST, f"at most {MAX_COLUMNS} columns; got {len(columns)}")
    if len(group_by) > MAX_GROUP_BY:
        raise AgentError(BAD_REQUEST, f"group_by takes at most {MAX_GROUP_BY} columns")
    if not (1 <= max_groups <= MAX_GROUPS_LIMIT):
        raise AgentError(BAD_REQUEST, f"max_groups must be 1 to {MAX_GROUPS_LIMIT}")
    for what, names in (("columns", columns), ("group_by", group_by)):
        if len(set(names)) != len(names):
            raise AgentError(BAD_REQUEST, f"{what} lists a column twice")
    overlap = set(columns) & set(group_by)
    if overlap:
        raise AgentError(BAD_REQUEST, f"{', '.join(sorted(overlap))} cannot be in both columns and group_by")
    cols = [_need(table, c) for c in columns]
    groups = [_need(table, g) for g in group_by]

    buckets: dict[tuple, list[int]] = {}
    for r in range(table.n_rows):
        buckets.setdefault(tuple(_key(g, r) for g in groups), []).append(r)
    if not groups:
        buckets = {(): list(range(table.n_rows))}
    keys = sorted(buckets, key=lambda k: tuple(_sort_key(v) for v in k))

    out_groups = []
    for key in keys[:max_groups]:
        rows = buckets[key]
        stats = {}
        for c in cols:
            vals = [c.values[r] for r in rows]
            stats[c.name] = numeric_stats(vals) if c.data_type == NUMERIC else character_stats(vals)
        out_groups.append({"key": {g.name: v for g, v in zip(groups, key)}, "n_rows": len(rows), "columns": stats})
    return {
        "table": table.name,
        "n_rows": table.n_rows,
        "group_by": group_by,
        "truncated": len(keys) > max_groups,
        "n_groups_total": len(keys),
        "groups": out_groups,
    }


def _need(t: Table, name: str) -> Column:
    col = t.column(name)
    if col is None:
        raise AgentError(COLUMN_NOT_FOUND, f"no column named {name}")
    if col.data_type not in (NUMERIC, CHARACTER):
        raise AgentError(BAD_REQUEST, f"{name} is {col.data_type}; only Numeric and Character columns can be summarized")
    return col


def _key(col: Column, r: int) -> Any:
    v = col.values[r]
    if is_missing(v):
        return None
    return float(v) if col.data_type == NUMERIC else str(v)


def _sort_key(v: Any) -> tuple:
    if v is None:
        return (2, 0.0, "")
    if isinstance(v, float):
        return (0, v, "")
    return (1, 0.0, v)


def _round(x: float | None) -> float | None:
    if x is None or math.isnan(x) or math.isinf(x):
        return None
    return float(f"{x:.6g}")

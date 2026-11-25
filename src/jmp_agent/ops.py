"""jmp_ops_v1: plan validation and the reference implementation of each op.

Written from the op contract in tymeline-integration-srv capabilities_jmp.go. No
JMP-Tools code was read or copied (several of its functions are GPL-3.0).

A plan is atomic: it is applied to a copy of the table and swapped in only if every
op succeeds, so a failing op leaves the table exactly as it was.

Semantics (the manifest names directions; this file is where they are defined):

- create_order(order_col_name="_OrigOrder_"): appends a Numeric/Ordinal column
  1..n_rows. A name that already exists gets JMP's " 2" suffix, so applying it
  twice adds two columns (the manifest marks apply_plan not idempotent).

- fill_missing(column, direction="backward", group_by=[], order_by=None):
  rows are visited in order_by order (stable; rows with a missing order value keep
  their place at the end), separately within each group_by group.
    backward : take the nearest earlier non-missing value (carry forward / LOCF)
    forward  : take the nearest later non-missing value (carry backward / NOCB)
    nearest  : the closer of the two by row distance; a tie takes the earlier one
  A row with no donor in that direction stays missing. Values never cross groups.

- to_numeric(column, sample_rate=1, change_threshold=1, allow_int=0):
  samples every k-th non-missing value, k = round(1/sample_rate); if the share that
  parses as a number is >= change_threshold the column becomes Numeric/Continuous
  and unparseable values become missing. Otherwise nothing changes and the op's
  result says why. allow_int=1 keeps the column Ordinal when every value is a whole
  number (JMP's integer-like numeric).

- run_jsl(script): handed to the backend; only JmpBackend can run it.
"""

from __future__ import annotations

from typing import Any, Callable

from jmp_agent.protocol import BAD_REQUEST, COLUMN_NOT_FOUND, OPS_SCHEMA, AgentError
from jmp_agent.table import CONTINUOUS, NUMERIC, ORDINAL, Column, Table, is_missing, parse_number

DEFAULT_ORDER_COL = "_OrigOrder_"
DIRECTIONS = ("backward", "forward", "nearest")

# op -> {field: required}. Must match op_params in capabilities_jmp.go; a test
# checks this against tests/fixtures/jmp_ops_v1.json exported from the server.
OP_FIELDS: dict[str, dict[str, bool]] = {
    "to_numeric": {"column": True, "sample_rate": False, "change_threshold": False, "allow_int": False},
    "create_order": {"order_col_name": False},
    "fill_missing": {"column": True, "direction": False, "group_by": False, "order_by": False},
    "run_jsl": {"script": True},
}

JslRunner = Callable[[Table, str], dict[str, Any]]


def validate_plan(plan: Any) -> list[dict[str, Any]]:
    """Shape check only (column existence is checked against the table)."""
    if not isinstance(plan, dict):
        raise AgentError(BAD_REQUEST, "plan must be a JSON object")
    if plan.get("schema") != OPS_SCHEMA:
        raise AgentError(BAD_REQUEST, f"schema must be {OPS_SCHEMA}")
    ops = plan.get("ops")
    if not isinstance(ops, list) or not ops:
        raise AgentError(BAD_REQUEST, "plan has no ops")
    for i, op in enumerate(ops):
        where = f"ops[{i}]"
        if not isinstance(op, dict):
            raise AgentError(BAD_REQUEST, f"{where} must be an object")
        name = op.get("op")
        if name not in OP_FIELDS:
            raise AgentError(BAD_REQUEST, f"{where}: unknown op {name!r}; known: {', '.join(OP_FIELDS)}")
        for field_name, required in OP_FIELDS[name].items():
            if required and (not isinstance(op.get(field_name), str) or not op[field_name].strip()):
                raise AgentError(BAD_REQUEST, f"{where} {name}: {field_name} is required")
        unknown = set(op) - set(OP_FIELDS[name]) - {"op"}
        if unknown:
            raise AgentError(BAD_REQUEST, f"{where} {name}: unknown field(s) {', '.join(sorted(unknown))}")
        _check_types(where, name, op)
    return ops


def apply_plan(table: Table, plan: Any, run_jsl: JslRunner | None = None) -> tuple[Table, list[dict[str, Any]]]:
    """Apply a plan to a copy of ``table``. Returns (new table, per-op results)."""
    ops = validate_plan(plan)
    work = table.clone()
    results = []
    for i, op in enumerate(ops):
        try:
            results.append(_apply_one(work, op, run_jsl))
        except AgentError as exc:
            raise AgentError(exc.code, f"ops[{i}] {op['op']}: {exc.message}") from exc
    return work, results


def _apply_one(t: Table, op: dict[str, Any], run_jsl: JslRunner | None) -> dict[str, Any]:
    name = op["op"]
    if name == "create_order":
        return create_order(t, op.get("order_col_name") or DEFAULT_ORDER_COL)
    if name == "fill_missing":
        return fill_missing(t, op["column"], op.get("direction") or "backward", op.get("group_by") or [], op.get("order_by"))
    if name == "to_numeric":
        return to_numeric(
            t, op["column"],
            float(op.get("sample_rate", 1)), float(op.get("change_threshold", 1)), int(op.get("allow_int", 0)),
        )
    if run_jsl is None:
        raise AgentError("not_supported", "run_jsl needs JMP; this backend cannot run JSL")
    return run_jsl(t, op["script"])


def create_order(t: Table, name: str = DEFAULT_ORDER_COL) -> dict[str, Any]:
    col_name = t.unique_name(name)
    t.add_column(Column(col_name, NUMERIC, ORDINAL, [float(i + 1) for i in range(t.n_rows)]))
    return {"op": "create_order", "column": col_name}


def fill_missing(
    t: Table, column: str, direction: str = "backward", group_by: list[str] | None = None, order_by: str | None = None,
) -> dict[str, Any]:
    target = _need(t, column)
    groups = [_need(t, g) for g in (group_by or [])]
    order = _need(t, order_by) if order_by else None
    if direction not in DIRECTIONS:
        raise AgentError(BAD_REQUEST, f"direction must be one of {', '.join(DIRECTIONS)}")

    # Partition rows into groups, keeping first-seen group order.
    buckets: dict[tuple, list[int]] = {}
    for r in range(t.n_rows):
        buckets.setdefault(tuple(_key(g.values[r]) for g in groups), []).append(r)

    filled = 0
    new_values = list(target.values)
    for rows in buckets.values():
        if order is not None:
            rows = _sorted_rows(rows, order.values)
        vals = [target.values[r] for r in rows]
        for pos, r in enumerate(rows):
            if not is_missing(vals[pos]):
                continue
            donor = _donor(vals, pos, direction)
            if donor is not None:
                new_values[r] = vals[donor]
                filled += 1
    target.values = new_values
    return {"op": "fill_missing", "column": column, "filled": filled, "still_missing": target.n_missing()}


def to_numeric(
    t: Table, column: str, sample_rate: float = 1, change_threshold: float = 1, allow_int: int = 0,
) -> dict[str, Any]:
    col = _need(t, column)
    if not (0 < sample_rate <= 1):
        raise AgentError(BAD_REQUEST, "sample_rate must be in (0, 1]")
    if not (0 <= change_threshold <= 1):
        raise AgentError(BAD_REQUEST, "change_threshold must be in [0, 1]")
    if col.data_type == NUMERIC:
        return {"op": "to_numeric", "column": column, "changed": False, "reason": "already numeric"}

    present = [v for v in col.values if not is_missing(v)]
    step = max(1, round(1 / sample_rate))
    sample = present[::step]
    if not sample:
        return {"op": "to_numeric", "column": column, "changed": False, "reason": "no values"}
    share = sum(1 for v in sample if parse_number(v) is not None) / len(sample)
    if share < change_threshold:
        return {
            "op": "to_numeric", "column": column, "changed": False,
            "reason": f"{share:.0%} of sampled values are numeric, threshold {change_threshold:.0%}",
        }

    numbers = [parse_number(v) for v in col.values]
    lost = sum(1 for v, n in zip(col.values, numbers) if not is_missing(v) and n is None)
    col.values = numbers
    col.data_type = NUMERIC
    whole = all(n is None or n.is_integer() for n in numbers)
    col.modeling_type = ORDINAL if allow_int and whole else CONTINUOUS
    return {"op": "to_numeric", "column": column, "changed": True, "became_missing": lost}


def _donor(vals: list[Any], pos: int, direction: str) -> int | None:
    before = next((i for i in range(pos - 1, -1, -1) if not is_missing(vals[i])), None)
    if direction == "backward":
        return before
    after = next((i for i in range(pos + 1, len(vals)) if not is_missing(vals[i])), None)
    if direction == "forward":
        return after
    if before is None:
        return after
    if after is None:
        return before
    return before if pos - before <= after - pos else after


def _sorted_rows(rows: list[int], order_values: list[Any]) -> list[int]:
    def sort_key(r: int) -> tuple:
        v = order_values[r]
        if is_missing(v):
            return (2, 0, "")
        n = parse_number(v)
        return (0, n, "") if n is not None else (1, 0, str(v))
    return sorted(rows, key=sort_key)


def _key(v: Any) -> Any:
    return None if is_missing(v) else v


def _need(t: Table, name: str) -> Column:
    col = t.column(name)
    if col is None:
        raise AgentError(COLUMN_NOT_FOUND, f"no column named {name}")
    return col


def _check_types(where: str, name: str, op: dict[str, Any]) -> None:
    def num(field_name: str) -> None:
        if field_name in op and (isinstance(op[field_name], bool) or not isinstance(op[field_name], (int, float))):
            raise AgentError(BAD_REQUEST, f"{where} {name}: {field_name} must be a number")

    if name == "to_numeric":
        num("sample_rate")
        num("change_threshold")
        if "allow_int" in op and op["allow_int"] not in (0, 1):
            raise AgentError(BAD_REQUEST, f"{where} to_numeric: allow_int must be 0 or 1")
    elif name == "fill_missing":
        if "direction" in op and op["direction"] not in DIRECTIONS:
            raise AgentError(BAD_REQUEST, f"{where} fill_missing: direction must be one of {', '.join(DIRECTIONS)}")
        gb = op.get("group_by", [])
        if not isinstance(gb, list) or not all(isinstance(g, str) for g in gb):
            raise AgentError(BAD_REQUEST, f"{where} fill_missing: group_by must be a list of column names")
        if "order_by" in op and op["order_by"] is not None and not isinstance(op["order_by"], str):
            raise AgentError(BAD_REQUEST, f"{where} fill_missing: order_by must be a column name")
    elif name == "create_order":
        if "order_col_name" in op and not isinstance(op["order_col_name"], str):
            raise AgentError(BAD_REQUEST, f"{where} create_order: order_col_name must be a string")

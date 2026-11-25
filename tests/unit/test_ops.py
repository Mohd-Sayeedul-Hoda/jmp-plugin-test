import pytest

from jmp_agent import ops
from jmp_agent.protocol import AgentError
from jmp_agent.table import CHARACTER, CONTINUOUS, NUMERIC, ORDINAL, Table


def runs():
    # Rows are deliberately out of Seq order to exercise order_by.
    return Table.from_csv_text(
        "Lot,Seq,Temperature,Batch\n"
        "A,2,,1\n"
        "A,1,70,2\n"
        "A,3,,x\n"
        "A,4,74,4\n"
        "B,1,,5\n"
        "B,2,80,6\n",
        name="Runs",
    )


def col(t, name):
    return t.column(name).values


def plan(*op_list):
    return {"schema": "jmp_ops_v1", "ops": list(op_list)}


def test_inferred_types():
    t = runs()
    assert t.column("Temperature").data_type == NUMERIC
    assert t.column("Batch").data_type == CHARACTER
    assert t.column("Temperature").n_missing() == 3


def test_create_order_and_name_clash():
    t = runs()
    ops.create_order(t)
    assert col(t, "_OrigOrder_") == [1.0, 2.0, 3.0, 4.0, 5.0, 6.0]
    assert t.column("_OrigOrder_").modeling_type == ORDINAL
    r = ops.create_order(t)
    assert r["column"] == "_OrigOrder_ 2"


def test_fill_backward_within_groups_in_order():
    t = runs()
    r = ops.fill_missing(t, "Temperature", "backward", ["Lot"], "Seq")
    # Lot A by Seq: 1->70, 2->None, 3->None, 4->74. Backward = previous value.
    assert col(t, "Temperature") == [70.0, 70.0, 70.0, 74.0, None, 80.0]
    # B's first row has nothing before it, and A's 70 must not leak into B.
    assert r["filled"] == 2 and r["still_missing"] == 1


def test_fill_forward():
    t = runs()
    ops.fill_missing(t, "Temperature", "forward", ["Lot"], "Seq")
    assert col(t, "Temperature") == [74.0, 70.0, 74.0, 74.0, 80.0, 80.0]


def test_fill_nearest_tie_takes_earlier():
    t = Table.from_csv_text("v\n1\n\n\n\n9\n", name="T")
    ops.fill_missing(t, "v", "nearest")
    # rows 1,2,3 missing: distance to 1 is 1,2,3; to 9 is 3,2,1 -> 1, 1 (tie), 9
    assert col(t, "v") == [1.0, 1.0, 1.0, 9.0, 9.0]


def test_fill_without_groups_uses_row_order():
    t = runs()
    ops.fill_missing(t, "Temperature")
    assert col(t, "Temperature") == [None, 70.0, 70.0, 74.0, 74.0, 80.0]


def test_fill_character_column():
    t = Table.from_csv_text("g\nx\n\ny\n", name="T")
    ops.fill_missing(t, "g", "backward")
    assert col(t, "g") == ["x", "x", "y"]


def test_to_numeric_threshold():
    t = runs()
    r = ops.to_numeric(t, "Batch", change_threshold=1)
    assert r["changed"] is False and "83%" in r["reason"]
    assert t.column("Batch").data_type == CHARACTER

    r = ops.to_numeric(t, "Batch", change_threshold=0.8)
    assert r == {"op": "to_numeric", "column": "Batch", "changed": True, "became_missing": 1}
    assert col(t, "Batch") == [1.0, 2.0, None, 4.0, 5.0, 6.0]
    assert t.column("Batch").modeling_type == CONTINUOUS


def test_to_numeric_allow_int():
    whole = Table.from_csv_text("c\n1\n2\nx\n", name="T")
    ops.to_numeric(whole, "c", change_threshold=0.5, allow_int=1)
    assert whole.column("c").modeling_type == ORDINAL
    fractional = Table.from_csv_text("c\n1.5\n2\nx\n", name="T")
    ops.to_numeric(fractional, "c", change_threshold=0.5, allow_int=1)
    assert fractional.column("c").modeling_type == CONTINUOUS


def test_to_numeric_sample_rate():
    t = Table.from_csv_text("c\n1\nx\n2\ny\n3\n", name="T")
    # every 2nd value: 1, 2, 3 -> all numeric
    assert ops.to_numeric(t, "c", sample_rate=0.5)["changed"] is True


def test_plan_is_atomic():
    t = runs()
    bad = plan({"op": "create_order"}, {"op": "fill_missing", "column": "Nope"})
    with pytest.raises(AgentError) as exc:
        ops.apply_plan(t, bad)
    assert exc.value.code == "column_not_found"
    assert "ops[1] fill_missing" in exc.value.message
    assert not t.has("_OrigOrder_")  # the original table is untouched


def test_manifest_example_plan_applies():
    t = Table.from_csv_text("Lot,Temperature,Batch\nA,1,1\nA,,2\nB,3,3\n", name="Runs")
    example = plan(
        {"op": "create_order"},
        {"op": "fill_missing", "column": "Temperature", "direction": "backward", "group_by": ["Lot"], "order_by": "_OrigOrder_"},
        {"op": "to_numeric", "column": "Batch", "sample_rate": 1, "change_threshold": 1, "allow_int": 0},
    )
    after, results = ops.apply_plan(t, example)
    assert [r["op"] for r in results] == ["create_order", "fill_missing", "to_numeric"]
    assert col(after, "Temperature") == [1.0, 1.0, 3.0]


@pytest.mark.parametrize("bad,match", [
    ("nope", "object"),
    ({"schema": "ops_schema_v1", "ops": [{"op": "create_order"}]}, "schema"),
    ({"schema": "jmp_ops_v1", "ops": []}, "no ops"),
    (plan({"op": "draw_line"}), "unknown op"),
    (plan({"op": "fill_missing"}), "column is required"),
    (plan({"op": "fill_missing", "column": "T", "direction": "previous"}), "direction"),
    (plan({"op": "fill_missing", "column": "T", "group_by": "Lot"}), "group_by"),
    (plan({"op": "fill_missing", "columns": ["T"], "column": "T"}), "unknown field"),
    (plan({"op": "to_numeric", "column": "T", "allow_int": 2}), "allow_int"),
    (plan({"op": "to_numeric", "column": "T", "sample_rate": "1"}), "number"),
    (plan({"op": "run_jsl"}), "script is required"),
])
def test_validate_rejects(bad, match):
    with pytest.raises(AgentError, match=match) as exc:
        ops.validate_plan(bad)
    assert exc.value.code == "bad_request"


def test_run_jsl_needs_jmp():
    with pytest.raises(AgentError) as exc:
        ops.apply_plan(runs(), plan({"op": "run_jsl", "script": "Print(1);"}))
    assert exc.value.code == "not_supported"

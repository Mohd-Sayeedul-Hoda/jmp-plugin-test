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


# ── rename_column, delete_column, set_modeling_type, sort_table ───────────────


def test_rename_then_later_ops_use_the_new_name():
    after, results = ops.apply_plan(runs(), plan(
        {"op": "rename_column", "column": "Temperature", "new_name": "  Temp_C "},
        {"op": "fill_missing", "column": "Temp_C", "group_by": ["Lot"], "order_by": "Seq"},
    ))
    assert results[0] == {"op": "rename_column", "column": "Temperature", "new_name": "Temp_C", "changed": True}
    assert not after.has("Temperature") and after.column("Temp_C").n_missing() == 1
    assert after.renames == [("Temperature", "Temp_C")]


def test_rename_same_name_is_a_noop():
    after, results = ops.apply_plan(runs(), plan({"op": "rename_column", "column": "Lot", "new_name": "Lot"}))
    assert results[0]["changed"] is False and after.renames == []


@pytest.mark.parametrize("new_name,match", [("Seq", "already exists"), ("x" * 256, "longer"), ("   ", "required")])
def test_rename_rejects(new_name, match):
    with pytest.raises(AgentError, match=match) as exc:
        ops.apply_plan(runs(), plan({"op": "rename_column", "column": "Lot", "new_name": new_name}))
    assert exc.value.code == "bad_request"


def test_rename_is_case_sensitive():
    after, _ = ops.apply_plan(runs(), plan({"op": "rename_column", "column": "Lot", "new_name": "seq"}))
    assert after.has("seq") and after.has("Seq")


def test_delete_column():
    after, results = ops.apply_plan(runs(), plan({"op": "delete_column", "column": "Batch"}))
    assert results == [{"op": "delete_column", "column": "Batch", "deleted": True}]
    assert [c.name for c in after.columns] == ["Lot", "Seq", "Temperature"]


def test_delete_last_column_and_other_types_refused():
    one = Table.from_csv_text("a\n1\n", name="T")
    with pytest.raises(AgentError, match="last column") as exc:
        ops.apply_plan(one, plan({"op": "delete_column", "column": "a"}))
    assert exc.value.code == "bad_request"
    t = runs()
    t.column("Batch").data_type = "Row State"
    with pytest.raises(AgentError, match="Row State"):
        ops.apply_plan(t, plan({"op": "delete_column", "column": "Batch"}))


def test_delete_missing_column():
    with pytest.raises(AgentError) as exc:
        ops.apply_plan(runs(), plan({"op": "delete_column", "column": "Nope"}))
    assert exc.value.code == "column_not_found"


def test_set_modeling_type():
    after, results = ops.apply_plan(runs(), plan(
        {"op": "set_modeling_type", "column": "Seq", "modeling_type": "Ordinal"},
        {"op": "set_modeling_type", "column": "Lot", "modeling_type": "Nominal"},
    ))
    assert results[0] == {"op": "set_modeling_type", "column": "Seq", "modeling_type": "Ordinal",
                          "previous": "Continuous", "changed": True}
    assert results[1]["changed"] is False
    assert after.column("Seq").modeling_type == ORDINAL


def test_set_modeling_type_character_cannot_be_continuous():
    with pytest.raises(AgentError, match="to_numeric") as exc:
        ops.apply_plan(runs(), plan({"op": "set_modeling_type", "column": "Lot", "modeling_type": "Continuous"}))
    assert exc.value.code == "bad_request"


def sort_tbl():
    # row: 0    1    2    3    4    5    6
    return Table.from_csv_text("k,n,s\n" "b,3,x\n" "a,,y\n" "b,1,z\n" ",2,w\n" "a,1,v\n" "b,,u\n" "a,3,t\n", name="S")


def test_sort_ascending_is_stable_and_missing_last():
    after, results = ops.apply_plan(sort_tbl(), plan({"op": "sort_table", "by": [{"column": "k"}]}))
    assert col(after, "s") == ["y", "v", "t", "x", "z", "u", "w"]
    assert after.row_order == [1, 4, 6, 0, 2, 5, 3]
    assert results[0] == {"op": "sort_table", "by": [{"column": "k", "order": "ascending"}], "rows": 7, "moved": 6}


def test_sort_descending_missing_still_last_and_ties_keep_order():
    after, _ = ops.apply_plan(sort_tbl(), plan({"op": "sort_table", "by": [{"column": "n", "order": "descending"}]}))
    assert col(after, "n") == [3.0, 3.0, 2.0, 1.0, 1.0, None, None]
    assert col(after, "s") == ["x", "t", "w", "z", "v", "y", "u"]


def test_sort_multi_key():
    after, _ = ops.apply_plan(sort_tbl(), plan({"op": "sort_table", "by": [
        {"column": "k", "order": "ascending"}, {"column": "n", "order": "descending"}]}))
    assert col(after, "s") == ["t", "v", "y", "x", "z", "u", "w"]


def test_sort_numeric_compares_numbers_and_character_is_case_sensitive():
    t = Table.from_csv_text("n,c\n10,b\n9,B\n100,a\n", name="T")
    after, _ = ops.apply_plan(t, plan({"op": "sort_table", "by": [{"column": "n"}]}))
    assert col(after, "n") == [9.0, 10.0, 100.0]
    after, _ = ops.apply_plan(t, plan({"op": "sort_table", "by": [{"column": "c"}]}))
    assert col(after, "c") == ["B", "a", "b"]


def test_two_sorts_compose_row_order():
    after, _ = ops.apply_plan(sort_tbl(), plan(
        {"op": "sort_table", "by": [{"column": "k"}]},
        {"op": "sort_table", "by": [{"column": "s"}]},
    ))
    assert col(after, "s") == ["t", "u", "v", "w", "x", "y", "z"]
    original = sort_tbl().column("s").values
    assert [original[r] for r in after.row_order] == col(after, "s")


def test_sort_refuses_other_data_types():
    t = sort_tbl()
    t.column("k").data_type = "Expression"
    with pytest.raises(AgentError, match="Expression") as exc:
        ops.apply_plan(t, plan({"op": "sort_table", "by": [{"column": "k"}]}))
    assert exc.value.code == "bad_request"


def test_new_ops_are_atomic():
    t = runs()
    with pytest.raises(AgentError):
        ops.apply_plan(t, plan(
            {"op": "rename_column", "column": "Lot", "new_name": "L"},
            {"op": "delete_column", "column": "Batch"},
            {"op": "sort_table", "by": [{"column": "Seq"}]},
            {"op": "fill_missing", "column": "Nope"},
        ))
    assert [c.name for c in t.columns] == ["Lot", "Seq", "Temperature", "Batch"]
    assert col(t, "Seq") == [2.0, 1.0, 3.0, 4.0, 1.0, 2.0] and t.row_order is None and t.renames == []


@pytest.mark.parametrize("bad,match", [
    (plan({"op": "rename_column", "column": "a"}), "new_name is required"),
    (plan({"op": "set_modeling_type", "column": "a", "modeling_type": "continuous"}), "modeling_type must be"),
    (plan({"op": "sort_table", "by": []}), "by is required"),
    (plan({"op": "sort_table", "by": "Lot"}), "by is required"),
    (plan({"op": "sort_table", "by": ["Lot"]}), "must be an object"),
    (plan({"op": "sort_table", "by": [{"column": "a", "order": "up"}]}), "order must be"),
    (plan({"op": "sort_table", "by": [{"col": "a"}]}), "unknown field"),
    (plan({"op": "sort_table", "by": [{"order": "ascending"}]}), "column is required"),
    (plan({"op": "sort_table", "by": [{"column": c} for c in "abcdef"]}), "at most 5"),
    (plan({"op": "delete_column", "column": 3}), "column is required"),
])
def test_validate_rejects_new_ops(bad, match):
    with pytest.raises(AgentError, match=match) as exc:
        ops.validate_plan(bad)
    assert exc.value.code == "bad_request"

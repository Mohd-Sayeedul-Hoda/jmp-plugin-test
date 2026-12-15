import pytest

from jmp_agent import stats
from jmp_agent.protocol import AgentError
from jmp_agent.table import Table


@pytest.mark.parametrize("xs,expect", [
    ([7.0], (7.0, 7.0, 7.0)),
    ([1.0, 2.0], (1.0, 1.5, 2.0)),            # ranks 0.75 -> min, 1.5, 2.25 -> max
    ([1.0, 2.0, 3.0, 4.0], (1.25, 2.5, 3.75)),
    ([1.0, 2.0, 3.0, 4.0, 5.0], (1.5, 3.0, 4.5)),
])
def test_quantiles_small_n(xs, expect):
    assert tuple(stats.quantile(xs, p) for p in (0.25, 0.5, 0.75)) == pytest.approx(expect)


def test_quantile_by_hand():
    # n = 7: q1 rank 2 -> 3; q3 rank 6 -> 15; p=0.1 rank 0.8 -> min; p=0.3 rank 2.4 -> 3 + 0.4*(4-3)
    xs = [1.0, 3.0, 4.0, 8.0, 9.0, 15.0, 20.0]
    assert stats.quantile(xs, 0.25) == 3.0
    assert stats.quantile(xs, 0.75) == 15.0
    assert stats.quantile(xs, 0.1) == 1.0
    assert stats.quantile(xs, 0.3) == pytest.approx(3.4)


def test_numeric_stats():
    s = stats.numeric_stats([2.0, None, 4.0, 4.0, 4.0, 5.0, 5.0, 7.0, 9.0])
    assert s["n"] == 8 and s["n_missing"] == 1
    assert s["mean"] == 5.0 and s["std"] == pytest.approx(2.13809, rel=1e-5)
    assert (s["min"], s["max"]) == (2.0, 9.0)


def test_std_needs_two_values_and_empty_column():
    assert stats.numeric_stats([3.0])["std"] is None
    empty = stats.numeric_stats([None, None])
    assert empty["n"] == 0 and empty["mean"] is None and empty["n_missing"] == 2


def test_rounding_to_6_significant_digits():
    assert stats.numeric_stats([1.0, 2.0, 2.0])["mean"] == 1.66667


def test_character_top_and_tie_order():
    vals = ["b", "a", "c", "b", "a", None, "", "d"]
    s = stats.character_stats(vals)
    assert s["n"] == 6 and s["n_missing"] == 2 and s["n_levels"] == 4
    assert s["top"] == [{"value": "a", "count": 2}, {"value": "b", "count": 2},
                        {"value": "c", "count": 1}, {"value": "d", "count": 1}]


def test_top_is_capped_at_10():
    assert len(stats.character_stats([str(i) for i in range(30)])["top"]) == 10


def runs():
    return Table.from_csv_text(
        "Lot,Shift,Yield,Grade\nB,1,90,x\nA,2,80,y\n,1,70,x\nA,1,,x\nB,2,95,z\n", name="Runs")


def test_summarize_whole_table():
    out = stats.summarize(runs(), ["Yield", "Grade"])
    assert out["table"] == "Runs" and out["n_rows"] == 5 and out["group_by"] == []
    assert out["n_groups_total"] == 1 and out["truncated"] is False
    g = out["groups"][0]
    assert g["key"] == {} and g["n_rows"] == 5
    assert g["columns"]["Yield"]["n"] == 4 and g["columns"]["Grade"]["n_levels"] == 3


def test_summarize_groups_sorted_missing_key_last():
    out = stats.summarize(runs(), ["Yield"], ["Lot"])
    assert [g["key"] for g in out["groups"]] == [{"Lot": "A"}, {"Lot": "B"}, {"Lot": None}]
    assert out["groups"][0]["columns"]["Yield"]["n_missing"] == 1
    assert out["groups"][1]["columns"]["Yield"]["mean"] == 92.5


def test_summarize_two_group_columns_and_truncation():
    out = stats.summarize(runs(), ["Yield"], ["Shift", "Lot"], max_groups=2)
    assert out["n_groups_total"] == 5 and out["truncated"] is True
    assert [g["key"] for g in out["groups"]] == [{"Shift": 1.0, "Lot": "A"}, {"Shift": 1.0, "Lot": "B"}]


@pytest.mark.parametrize("kwargs,code,match", [
    ({"columns": []}, "bad_request", "required"),
    ({"columns": ["Nope"]}, "column_not_found", "Nope"),
    ({"columns": ["Yield"], "group_by": ["Nope"]}, "column_not_found", "Nope"),
    ({"columns": ["Yield"], "group_by": ["Yield"]}, "bad_request", "both"),
    ({"columns": ["Yield", "Yield"]}, "bad_request", "twice"),
    ({"columns": ["Yield"], "group_by": ["Lot", "Shift", "Grade"]}, "bad_request", "at most 2"),
    ({"columns": ["Yield"], "max_groups": 0}, "bad_request", "max_groups"),
    ({"columns": ["Yield"], "max_groups": 201}, "bad_request", "max_groups"),
    ({"columns": ["c%d" % i for i in range(51)]}, "bad_request", "at most 50"),
])
def test_summarize_errors(kwargs, code, match):
    with pytest.raises(AgentError, match=match) as exc:
        stats.summarize(runs(), **kwargs)
    assert exc.value.code == code


def test_summarize_refuses_other_data_types():
    t = runs()
    t.column("Grade").data_type = "Row State"
    with pytest.raises(AgentError, match="Row State"):
        stats.summarize(t, ["Grade"])

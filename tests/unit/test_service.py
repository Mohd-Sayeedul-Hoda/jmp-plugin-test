import base64
import hashlib

import pytest

from jmp_agent.backend import MemoryBackend
from jmp_agent.protocol import AgentError
from jmp_agent.service import CommandService
from jmp_agent.table import Table

CSV = "Lot,Temperature\nA,1\nA,\nB,3\n"


def svc():
    t = Table.from_csv_text(CSV, name="Runs", document="Runs.jmp")
    return CommandService(MemoryBackend(t))


def test_get_status():
    s = svc().handle("get_status", {})
    assert s["cad_kind"] == "jmp"
    assert s["table"] == "Runs" and s["document"] == "Runs.jmp"
    assert s["n_rows"] == 3 and s["n_cols"] == 2


def test_get_status_without_a_table():
    s = CommandService(MemoryBackend()).handle("get_status", None)
    assert s["table"] == "" and s["columns"] == []


def test_extract_is_metadata_only():
    out = svc().handle("extract", {"columns": ["Temperature"]})
    assert out["columns"] == [
        {"name": "Temperature", "data_type": "Numeric", "modeling_type": "Continuous", "n_missing": 1}
    ]
    assert "values" not in str(out)


def test_extract_errors():
    with pytest.raises(AgentError) as e:
        svc().handle("extract", {"columns": ["Nope"]})
    assert e.value.code == "column_not_found"
    with pytest.raises(AgentError) as e:
        svc().handle("extract", {"table": "Other"})
    assert e.value.code == "no_table"


def test_apply_plan_reply_and_state():
    s = svc()
    out = s.handle("apply_plan", {
        "schema": "jmp_ops_v1", "plan_id": "p1",
        "ops": [{"op": "fill_missing", "column": "Temperature", "group_by": ["Lot"]}],
    })
    assert out["ok"] is True and out["applied"] == 1 and out["plan_id"] == "p1"
    assert out["columns"][1]["n_missing"] == 0
    # The change is visible to the next read.
    assert s.handle("extract", {"columns": ["Temperature"]})["columns"][0]["n_missing"] == 0


def test_export_csv():
    out = svc().handle("export", {"format": "csv"})
    data = base64.b64decode(out["content_base64"])
    assert data.decode() == CSV
    assert out["sha256"] == hashlib.sha256(data).hexdigest()
    assert out["size_bytes"] == len(data)


def test_export_jmp_outside_jmp():
    with pytest.raises(AgentError) as e:
        svc().handle("export", {"format": "jmp"})
    assert e.value.code == "not_supported"


def test_unknown_command_and_bad_payload():
    with pytest.raises(AgentError) as e:
        svc().handle("run_checks", {})
    assert e.value.code == "not_supported"
    with pytest.raises(AgentError) as e:
        svc().handle("extract", ["x"])
    assert e.value.code == "bad_request"


def test_summarize():
    out = svc().handle("summarize", {"columns": ["Temperature"], "group_by": ["Lot"]})
    assert [g["key"] for g in out["groups"]] == [{"Lot": "A"}, {"Lot": "B"}]
    a = out["groups"][0]["columns"]["Temperature"]
    assert a == {"type": "Numeric", "n": 1, "n_missing": 1, "mean": 1.0, "std": None,
                 "min": 1.0, "q1": 1.0, "median": 1.0, "q3": 1.0, "max": 1.0}


@pytest.mark.parametrize("payload,match", [
    ({}, "columns is required"),
    ({"columns": "Temperature"}, "list of strings"),
    ({"columns": ["Temperature"], "group_by": "Lot"}, "list of strings"),
    ({"columns": ["Temperature"], "max_groups": True}, "integer"),
    ({"columns": ["Temperature"], "max_groups": 2.5}, "integer"),
    ({"columns": ["Temperature"], "where": "x"}, "unknown field"),
])
def test_summarize_payload_errors(payload, match):
    with pytest.raises(AgentError, match=match) as e:
        svc().handle("summarize", payload)
    assert e.value.code == "bad_request"


def test_open_report_dry_run():
    out = svc().handle("open_report", {"schema": "jmp_report_v1", "report": "graph_builder",
                                       "chart": "histogram", "x": "Temperature"})
    assert out["ok"] is True and out["report"] == "graph_builder" and out["chart"] == "histogram"
    assert out["drawn"] is False and out["table"] == "Runs"
    assert "Histogram( X, Legend( 1 ) )" in out["jsl"]
    dist = svc().handle("open_report", {"schema": "jmp_report_v1", "report": "distribution", "columns": ["Lot"]})
    assert "chart" not in dist and "Distribution(" in dist["jsl"]


def test_open_report_errors():
    with pytest.raises(AgentError) as e:
        svc().handle("open_report", {"schema": "jmp_report_v1", "report": "graph_builder", "chart": "histogram", "x": "Nope"})
    assert e.value.code == "column_not_found"
    with pytest.raises(AgentError) as e:
        svc().handle("open_report", {"schema": "jmp_report_v1", "report": "distribution", "columns": ["Lot"], "table": "Other"})
    assert e.value.code == "no_table"

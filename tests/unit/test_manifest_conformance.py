"""The add-in must implement exactly what the server's JMPDesktop manifest advertises.

tests/fixtures/jmp_manifest.json is exported from tymeline-integration-srv
(plugingateway.Capabilities("JMPDesktop")). Re-export it when the manifest changes:
see README.md, "Refreshing the manifest fixture".
"""

import json
from pathlib import Path

from jmp_agent import ops, reports, stats
from jmp_agent.backend import MemoryBackend
from jmp_agent.protocol import COMMANDS, OPS_SCHEMA, PROTOCOL_VERSION
from jmp_agent.service import CommandService
from jmp_agent.table import Table

MANIFEST = json.loads((Path(__file__).parents[1] / "fixtures" / "jmp_manifest.json").read_text())


def test_header():
    assert MANIFEST["platform"] == "JMPDesktop"
    assert MANIFEST["protocol_version"] == PROTOCOL_VERSION


def test_commands_match():
    assert {c["name"] for c in MANIFEST["capabilities"]} == set(COMMANDS)


def test_ops_and_fields_match():
    vocab = MANIFEST["vocabulary"]
    assert vocab["schema"] == OPS_SCHEMA
    assert set(vocab["ops"]) == set(ops.OP_FIELDS)
    for op, fields in vocab["op_params"].items():
        assert set(fields) == set(ops.OP_FIELDS[op]), op
    assert vocab["fill_directions"] == list(ops.DIRECTIONS)
    assert vocab["default_order_col"] == ops.DEFAULT_ORDER_COL


def test_required_fields_match_the_manifest_text():
    for op, fields in MANIFEST["vocabulary"]["op_params"].items():
        for name, text in fields.items():
            assert ("required" in text) == ops.OP_FIELDS[op][name], f"{op}.{name}"


def test_published_example_plan_validates_and_applies():
    example = MANIFEST["vocabulary"]["example"]
    ops.validate_plan(example)
    t = Table.from_csv_text("Lot,Temperature,Batch\nA,1,1\nA,,2\n", name="Runs")
    ops.apply_plan(t, example)


def test_replies_carry_the_advertised_fields():
    t = Table.from_csv_text("Lot,Temperature\nA,1\nA,\n", name="Runs", document="Runs.jmp")
    svc = CommandService(MemoryBackend(t))
    by_name = {c["name"]: c for c in MANIFEST["capabilities"]}
    payloads = {
        "get_status": {},
        "extract": {},
        "apply_plan": {"schema": OPS_SCHEMA, "ops": [{"op": "create_order"}]},
        "export": {"format": "csv"},
        "summarize": {"columns": ["Temperature"]},
        "open_report": {"schema": reports.REPORT_SCHEMA, "report": "graph_builder", "chart": "histogram", "x": "Temperature"},
    }
    for name, payload in payloads.items():
        reply = svc.handle(name, payload)
        advertised = set(by_name[name]["output_schema"].get("properties", {}))
        missing = advertised - set(reply)
        assert not missing, f"{name} reply lacks {missing}"


def test_apply_plan_needs_a_lease_and_reads_do_not():
    lease = {c["name"]: c["requires_lease"] for c in MANIFEST["capabilities"]}
    assert lease == {"get_status": False, "extract": False, "apply_plan": True, "export": False,
                     "summarize": False, "open_report": False}


def test_vocabulary_lists_the_new_enums():
    vocab = MANIFEST["vocabulary"]
    assert vocab["modeling_types"] == list(ops.MODELING_TYPES)
    assert vocab["sort_orders"] == list(ops.SORT_ORDERS)


REPORT_VOCAB = MANIFEST["report_vocabulary"]


def test_report_vocabulary_matches():
    assert REPORT_VOCAB["schema"] == reports.REPORT_SCHEMA
    assert REPORT_VOCAB["reports"] == list(reports.REPORTS)
    assert REPORT_VOCAB["charts"] == list(reports.CHARTS)
    assert REPORT_VOCAB["summaries"] == list(reports.SUMMARIES)
    assert set(REPORT_VOCAB["chart_types"]) == set(reports.CHARTS)
    assert set(REPORT_VOCAB["common_params"]) == set(reports.COMMON_FIELDS)
    for name, text in REPORT_VOCAB["common_params"].items():
        assert ("required" in text) == reports.COMMON_FIELDS[name], name
    assert set(REPORT_VOCAB["report_params"]) == set(reports.REPORT_FIELDS)
    for report, fields in REPORT_VOCAB["report_params"].items():
        assert set(fields) == set(reports.REPORT_FIELDS[report]), report
        for name, text in fields.items():
            assert (", required" in text.split(":")[0]) == reports.REPORT_FIELDS[report][name], f"{report}.{name}"


def test_open_report_input_schema_covers_every_field():
    by_name = {c["name"]: c for c in MANIFEST["capabilities"]}
    props = set(by_name["open_report"]["input_schema"]["properties"])
    every = set(reports.COMMON_FIELDS)
    for fields in reports.REPORT_FIELDS.values():
        every |= set(fields)
    assert props == every
    assert by_name["open_report"]["input_schema"]["properties"]["chart"]["enum"] == list(reports.CHARTS)


def test_summarize_input_schema_matches():
    by_name = {c["name"]: c for c in MANIFEST["capabilities"]}
    schema = by_name["summarize"]["input_schema"]
    assert set(schema["properties"]) == set(stats.SUMMARIZE_FIELDS)
    assert set(schema["required"]) == {k for k, req in stats.SUMMARIZE_FIELDS.items() if req}
    assert schema["properties"]["columns"]["maxItems"] == stats.MAX_COLUMNS
    assert schema["properties"]["max_groups"]["maximum"] == stats.MAX_GROUPS_LIMIT


def test_published_report_examples_validate():
    t = Table.from_csv_text("Lot,Temperature,Yield\nA,1,2\nB,3,4\n", name="Runs")
    for example in REPORT_VOCAB["examples"]:
        spec = reports.validate(example, t)
        reports.build_jsl(spec, "Runs")

"""The add-in must implement exactly what the server's JMPDesktop manifest advertises.

tests/fixtures/jmp_manifest.json is exported from tymeline-integration-srv
(plugingateway.Capabilities("JMPDesktop")). Re-export it when the manifest changes:
see README.md, "Refreshing the manifest fixture".
"""

import json
from pathlib import Path

from jmp_agent import ops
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
    }
    for name, payload in payloads.items():
        reply = svc.handle(name, payload)
        advertised = set(by_name[name]["output_schema"].get("properties", {}))
        missing = advertised - set(reply)
        assert not missing, f"{name} reply lacks {missing}"


def test_apply_plan_needs_a_lease_and_reads_do_not():
    lease = {c["name"]: c["requires_lease"] for c in MANIFEST["capabilities"]}
    assert lease == {"get_status": False, "extract": False, "apply_plan": True, "export": False}

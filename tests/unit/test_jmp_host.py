"""JmpBackend and the JMP window's entry points, against a fake jmp module.

The fake answers the structure script the way the JSL in jmp_host would (one T line,
C lines, S lines) and records every write script, so these tests pin down what JMP
is asked to do. Whether real JMP accepts that JSL is checked in JMP itself (the
Diagnostics button).
"""

import json
import math
import re
import sys
import threading
import time
import types

import pytest
from websockets.sync.server import serve

from jmp_agent import jmp_entry
from jmp_agent.jmp_host import Direct, JmpBackend, MainThread, jsl_str
from jmp_agent.protocol import AgentError

NAN = float("nan")


class FakeColumn(list):
    pass


class FakeTable:
    def __init__(self, name, columns, modeling, selected=()):
        self.name = name
        self.columns = {k: FakeColumn(v) for k, v in columns.items()}
        self.modeling = dict(modeling)
        self.selected = list(selected)

    def __getitem__(self, key):
        return self.columns[key]


class FakeJmp(types.ModuleType):
    def __init__(self, table=None, fail_writes=False):
        super().__init__("jmp")
        self.__version__ = "19.0-fake"
        self.table = table
        self.fail_writes = fail_writes
        self.writes = []
        self.threads = set()

    def current(self):
        return self.table

    def run_jsl(self, script):
        self.threads.add(threading.get_ident())
        path = re.search(r'Save Text File\( "([^"]+)"', script).group(1).replace("\\!\\", "\\")
        if "Get Selected Columns" in script:
            text = self._meta()
        else:
            self.writes.append(script)
            text = "err\nfake write failure" if self.fail_writes and "Try( tymDt" not in script else "ok\nok"
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(text)

    def _meta(self):
        t = self.table
        if t is None:
            return "err\nThere is no current data table"
        n = len(next(iter(t.columns.values())))
        lines = [f"ok\nT\t{t.name}\tC:\\data\\{t.name}.jmp\t{n}\t{len(t.columns)}"]
        for name, values in t.columns.items():
            dtype = "Numeric" if all(isinstance(v, float) for v in values) else "Character"
            missing = sum(1 for v in values if v == "" or (isinstance(v, float) and math.isnan(v)))
            lines.append(f"C\t{name}\t{dtype}\t{t.modeling[name]}\t{missing}")
        lines += [f"S\t{s}" for s in t.selected]
        return "\n".join(lines) + "\n"


def runs_table():
    return FakeTable(
        "Runs",
        {"Lot": ["A", "A", "A", "B", "B"], "Seq": [1.0, 2.0, 3.0, 1.0, 2.0],
         "Temperature": [70.1, NAN, NAN, NAN, 69.8], "Batch": ["1", "2", "x", "4", "5"]},
        {"Lot": "Nominal", "Seq": "Continuous", "Temperature": "Continuous", "Batch": "Nominal"},
        selected=["Temperature"],
    )


def test_jsl_str_escapes():
    assert jsl_str('a"b\\c\nd') == '"a\\!"b\\!\\c\\!nd"'


def test_status_reads_structure_only():
    fake = FakeJmp(runs_table())
    snap = JmpBackend(Direct(), fake).current_table().snapshot()
    assert snap["table"] == "Runs" and snap["n_rows"] == 5 and snap["n_cols"] == 4
    temp = next(c for c in snap["columns"] if c["name"] == "Temperature")
    assert temp == {"name": "Temperature", "data_type": "Numeric", "modeling_type": "Continuous", "n_missing": 3}
    assert snap["selected_columns"] == ["Temperature"]
    assert fake.writes == []


def test_no_table():
    with pytest.raises(AgentError) as err:
        JmpBackend(Direct(), FakeJmp(None)).current_table()
    assert err.value.code == "no_table"


def test_fill_missing_writes_only_that_column_exactly():
    fake = FakeJmp(runs_table())
    after, results = JmpBackend(Direct(), fake).apply_plan({"schema": "jmp_ops_v1", "ops": [
        {"op": "fill_missing", "column": "Temperature", "group_by": ["Lot"], "order_by": "Seq"}]})
    assert results == [{"op": "fill_missing", "column": "Temperature", "filled": 2, "still_missing": 1}]
    assert len(fake.writes) == 1
    script = fake.writes[0]
    assert 'Column( tymDt, "Temperature" ) << Set Values( [70.1, 70.1, 70.1, ., 69.8] );' in script
    assert "Batch" not in script and "Lot" not in script.split("Set Values")[0].split("Data Table")[-1]
    snap = after.snapshot()
    assert next(c for c in snap["columns"] if c["name"] == "Temperature")["n_missing"] == 1
    # Unread columns keep JMP's own missing counts.
    assert next(c for c in snap["columns"] if c["name"] == "Lot")["n_missing"] == 0


def test_create_order_and_to_numeric_jsl():
    fake = FakeJmp(runs_table())
    JmpBackend(Direct(), fake).apply_plan({"schema": "jmp_ops_v1", "ops": [
        {"op": "create_order"},
        {"op": "to_numeric", "column": "Batch", "change_threshold": 0.5}]})
    script = fake.writes[0]
    assert 'tymDt << New Column( "_OrigOrder_", Numeric, "Ordinal" );' in script
    assert 'Column( tymDt, "_OrigOrder_" ) << Set Values( [1.0, 2.0, 3.0, 4.0, 5.0] );' in script
    assert 'Column( tymDt, "Batch" ) << Data Type( Numeric );' in script
    assert 'Column( tymDt, "Batch" ) << Set Values( [1.0, 2.0, ., 4.0, 5.0] );' in script
    assert 'Column( tymDt, "Batch" ) << Set Modeling Type( "Continuous" );' in script


def test_failed_write_is_undone_and_reported():
    fake = FakeJmp(runs_table(), fail_writes=True)
    with pytest.raises(AgentError) as err:
        JmpBackend(Direct(), fake).apply_plan({"schema": "jmp_ops_v1", "ops": [
            {"op": "create_order"}, {"op": "fill_missing", "column": "Temperature"}]})
    assert err.value.code == "jsl_failed" and "nothing was kept" in err.value.message
    undo = fake.writes[1]
    assert 'Try( tymDt << Delete Columns( "_OrigOrder_" ) );' in undo
    assert 'Column( tymDt, "Temperature" ) << Set Values( [70.1, ., ., ., 69.8] )' in undo


def test_run_jsl_op_is_refused():
    with pytest.raises(AgentError) as err:
        JmpBackend(Direct(), FakeJmp(runs_table())).apply_plan(
            {"schema": "jmp_ops_v1", "ops": [{"op": "run_jsl", "script": "Close All()"}]})
    assert err.value.code == "not_supported"


def test_main_thread_runs_calls_in_pump_only():
    main = MainThread()
    got = []
    worker = threading.Thread(target=lambda: got.append(main.call(lambda: threading.get_ident(), timeout=5)))
    worker.start()
    time.sleep(0.1)
    assert got == []  # nothing runs until the main thread pumps
    main.pump()
    worker.join(5)
    assert got == [threading.get_ident()]


def test_main_thread_times_out_without_pump():
    main = MainThread()
    errors = []

    def call():
        try:
            main.call(lambda: 1, timeout=0.1)
        except AgentError as exc:
            errors.append(exc.code)

    t = threading.Thread(target=call)
    t.start()
    t.join(5)
    assert errors == ["internal_error"]


# ── the window's flow: connect, ask, agent commands run on pump, reply ─────────


class FakeAgentBackend:
    """Speaks like autocad-agent-backend: on agent_request, reads the table, replies."""

    def __init__(self):
        self.hello = None
        self.server = serve(self._handler, "127.0.0.1", 0)
        self.port = self.server.socket.getsockname()[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def _handler(self, ws):
        self.hello = json.loads(ws.recv(timeout=5))
        for raw in ws:
            frame = json.loads(raw)
            if frame.get("event") != "agent_request":
                continue
            rid = frame["payload"]["request_id"]
            ws.send(json.dumps({"type": "event", "event": "agent_progress", "payload": {"request_id": rid, "message": "Reading table"}}))
            ws.send(json.dumps({"id": "c1", "type": "get_status", "payload": {}}))
            status = json.loads(ws.recv(timeout=10))
            ws.send(json.dumps({"type": "event", "event": "agent_reply", "payload": {
                "request_id": rid, "ok": True, "message": f"{status['payload']['table']} has {status['payload']['n_rows']} rows"}}))


def test_window_flow(monkeypatch, tmp_path):
    monkeypatch.setenv("JMP_AGENT_CONFIG_DIR", str(tmp_path))
    fake = FakeJmp(runs_table())
    monkeypatch.setitem(sys.modules, "jmp", fake)
    monkeypatch.setattr(jmp_entry, "_S", jmp_entry._State())
    backend = FakeAgentBackend()
    try:
        assert "Not paired yet" in jmp_entry.setup(str(tmp_path))
        token = jmp_entry.pairing.make_token(f"ws://127.0.0.1:{backend.port}/v1/plugin/connect", "dev")
        assert "connecting" in jmp_entry.connect(token)

        lines = []
        deadline = time.time() + 10
        while jmp_entry.status_text().startswith("Connected") is False and time.time() < deadline:
            lines.append(jmp_entry.pump())
        assert jmp_entry.status_text().startswith("Connected")
        hello = backend.hello["payload"]
        assert hello["cad_kind"] == "jmp" and hello["jmp_version"] == "19.0-fake" and hello["document"] == "Runs.jmp"

        # No timer has ticked, so ask() serves the agent's turn itself before returning.
        assert not jmp_entry.timer_alive()
        assert jmp_entry.ask("how big is the table?") == ""
        lines.append(jmp_entry.pump())
        text = "\n".join(lines)
        assert "   ... Reading table" in text
        assert "Agent: Runs has 5 rows" in text
        # Every JMP call ran on this (the "main") thread, through pump.
        assert fake.threads == {threading.get_ident()}
        assert "JSL bridge OK" in jmp_entry.diagnose()
    finally:
        jmp_entry.disconnect()
        backend.server.shutdown()

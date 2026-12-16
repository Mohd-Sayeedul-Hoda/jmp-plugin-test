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
        elif "<< Get Values;\ntymL" in script:  # a numeric column read through JSL
            col = re.search(r'Column\( tymDt, "([^"]+)" \) << Get Values', script).group(1)
            stored = getattr(self.table.columns[col], "stored", self.table.columns[col])
            text = "ok\n" + "\n".join("." if isinstance(v, float) and math.isnan(v) else repr(float(v)) for v in stored)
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
            values = getattr(values, "stored", values)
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
        while jmp_entry.status_text().startswith("Online") is False and time.time() < deadline:
            lines.append(jmp_entry.pump())
        assert jmp_entry.status_text().startswith("Online")
        hello = backend.hello["payload"]
        assert hello["cad_kind"] == "jmp" and hello["jmp_version"] == "19.0-fake" and hello["document"] == "Runs.jmp"

        # No timer has ticked, so ask() serves the agent's turn itself before returning.
        assert not jmp_entry.timer_alive()
        assert jmp_entry.ask("how big is the table?") == ""
        lines.append(jmp_entry.pump())
        text = "\n".join(lines)
        assert "   ... Reading table" in text
        assert "Agent: Runs has 5 rows" in text
        assert jmp_entry.pump_chat() == ""
        assert json.loads(jmp_entry.chat_json("Tymeline: asked the agent to stop.")) == [
            {"role": "system", "text": "asked the agent to stop."}]
        # Every JMP call ran on this (the "main") thread, through pump.
        assert fake.threads == {threading.get_ident()}
        diag = jmp_entry.diagnose()
        assert "JSL bridge OK" in diag
        assert "graph_builder scatter + title: ok" in diag and "distribution: ok" in diag
        assert "sort (Replace Table, by helper column): ok" in diag
    finally:
        jmp_entry.disconnect()
        backend.server.shutdown()


# ── date/time columns: JMP's Python cannot convert every value ────────────────


class DateColumn(FakeColumn):
    """Like JMP's Python on a date-formatted column: iterating fails on a bad value."""

    def __init__(self, stored, error=True):
        super().__init__(stored)
        self.stored, self.error = list(stored), error

    def __iter__(self):
        if self.error:
            raise ValueError("year 0 is out of range")
        import datetime
        base = datetime.datetime(1904, 1, 1)
        return iter([base + datetime.timedelta(seconds=v) if not math.isnan(v) else v for v in self.stored])


@pytest.mark.parametrize("error", [True, False])
def test_date_column_values_come_from_jsl(error):
    t = runs_table()
    t.columns["When"] = DateColumn([0.0, 3786825600.0, NAN, 60.0, 1.5], error=error)
    t.modeling["When"] = "Continuous"
    fake = FakeJmp(t)
    csv = JmpBackend(Direct(), fake).export(None, "csv").decode()
    lines = csv.splitlines()
    assert lines[0].endswith(",When")
    assert [line.rsplit(",", 1)[1] for line in lines[1:]] == ["0", "3786825600", "", "60", "1.5"]


# ── rename, delete, modeling type, sort ───────────────────────────────────────


def apply(fake, *op_list):
    return JmpBackend(Direct(), fake).apply_plan({"schema": "jmp_ops_v1", "ops": list(op_list)})


def test_rename_writes_set_name_and_keeps_jmp_missing_count():
    fake = FakeJmp(runs_table())
    after, _ = apply(fake, {"op": "rename_column", "column": "Temperature", "new_name": "Temp_C"})
    script = fake.writes[0]
    assert 'Column( tymDt, "Temperature" ) << Set Name( "Temp_C" );' in script
    assert "Set Values" not in script and "Sort(" not in script
    temp = next(c for c in after.snapshot()["columns"] if c["name"] == "Temp_C")
    assert temp["n_missing"] == 3


def test_swapping_names_goes_through_temporary_names():
    fake = FakeJmp(runs_table())
    apply(fake,
          {"op": "rename_column", "column": "Lot", "new_name": "tmp"},
          {"op": "rename_column", "column": "Batch", "new_name": "Lot"},
          {"op": "rename_column", "column": "tmp", "new_name": "Batch"})
    s = fake.writes[0]
    order = [s.index(x) for x in (
        'Column( tymDt, "Lot" ) << Set Name( "_tym_rename_0_" )',
        'Column( tymDt, "Batch" ) << Set Name( "_tym_rename_1_" )',
        'Column( tymDt, "_tym_rename_0_" ) << Set Name( "Batch" )',
        'Column( tymDt, "_tym_rename_1_" ) << Set Name( "Lot" )')]
    assert order == sorted(order)


def test_delete_column_and_its_undo():
    fake = FakeJmp(runs_table(), fail_writes=True)
    with pytest.raises(AgentError):
        apply(fake, {"op": "delete_column", "column": "Batch"}, {"op": "create_order"})
    assert 'tymDt << Delete Columns( "Batch" );' in fake.writes[0]
    undo = fake.writes[1]
    assert 'Try( tymDt << New Column( "Batch", Character, "Nominal" );' in undo
    assert 'Column( tymDt, "Batch" ) << Set Values( {"1", "2", "x", "4", "5"} ) );' in undo


def test_delete_then_reuse_the_name():
    fake = FakeJmp(runs_table())
    apply(fake, {"op": "delete_column", "column": "Lot"}, {"op": "rename_column", "column": "Batch", "new_name": "Lot"})
    s = fake.writes[0]
    assert s.index('Delete Columns( "Lot" )') < s.index('Column( tymDt, "Batch" ) << Set Name( "Lot" )')


def test_rename_then_delete_uses_the_jmp_name_and_reads_its_values():
    fake = FakeJmp(runs_table(), fail_writes=True)
    with pytest.raises(AgentError):
        apply(fake, {"op": "rename_column", "column": "Batch", "new_name": "B"}, {"op": "delete_column", "column": "B"},
              {"op": "create_order"})
    assert 'tymDt << Delete Columns( "Batch" );' in fake.writes[0] and "Set Name" not in fake.writes[0]
    assert '{"1", "2", "x", "4", "5"}' in fake.writes[1]


def test_set_modeling_type_only_sets_the_type():
    fake = FakeJmp(runs_table())
    after, results = apply(fake, {"op": "set_modeling_type", "column": "Seq", "modeling_type": "Ordinal"})
    assert results[0]["previous"] == "Continuous"
    script = fake.writes[0]
    assert 'Column( tymDt, "Seq" ) << Set Modeling Type( "Ordinal" );' in script
    assert "Set Values" not in script


def test_sort_writes_target_positions_and_lets_jmp_move_rows():
    fake = FakeJmp(runs_table())
    after, results = apply(fake, {"op": "sort_table", "by": [{"column": "Seq"}]})
    # Seq = [1, 2, 3, 1, 2] -> new order of original rows: 0, 3, 1, 4, 2
    assert after.row_order == [0, 3, 1, 4, 2] and results[0]["moved"] == 4
    s = fake.writes[0]
    assert 'Column( tymDt, "_tym_sort_key_" ) << Set Values( [1, 3, 5, 2, 4] );' in s
    assert 'tymDt << Sort( By( Column( tymDt, "_tym_sort_key_" ) ), Order( Ascending ), Replace Table );' in s
    assert 'tymDt << New Column( "_tym_undo_order_", Numeric, "Ordinal", Formula( Row() ) );' in s
    assert 'tymDt << Delete Columns( "_tym_undo_order_" );\ntymResult = "ok";' in s
    assert "Set Values( [70.1" not in s  # no other column is rewritten


def test_already_sorted_writes_nothing():
    fake = FakeJmp(runs_table())
    apply(fake, {"op": "sort_table", "by": [{"column": "Lot"}]})
    assert fake.writes == []


def test_sort_and_fill_write_values_in_original_row_order():
    fake = FakeJmp(runs_table())
    after, _ = apply(fake, {"op": "sort_table", "by": [{"column": "Seq"}]}, {"op": "fill_missing", "column": "Temperature"})
    # Sorted temps 70.1, ., ., 69.8, . fill backward to 70.1, 70.1, 70.1, 69.8, 69.8;
    # back in original row order (rows 0, 3, 1, 4, 2):
    s = fake.writes[0]
    assert 'Column( tymDt, "Temperature" ) << Set Values( [70.1, 70.1, 69.8, 70.1, 69.8] );' in s
    assert s.index("Set Values( [70.1, 70.1, 69.8") < s.index("Sort( By")
    assert after.column("Temperature").values == [70.1, 70.1, 70.1, 69.8, 69.8]


def test_failed_sort_plan_restores_row_order_before_values():
    fake = FakeJmp(runs_table(), fail_writes=True)
    with pytest.raises(AgentError):
        apply(fake, {"op": "delete_column", "column": "Batch"},
              {"op": "sort_table", "by": [{"column": "Seq", "order": "descending"}]},
              {"op": "fill_missing", "column": "Temperature"})
    undo = fake.writes[1]
    resort = undo.index('Sort( By( Column( tymDt, "_tym_undo_order_" ) ), Order( Ascending ), Replace Table )')
    assert resort < undo.index('Column( tymDt, "Temperature" ) << Set Values( [70.1, ., ., ., 69.8] )')
    assert resort < undo.index('New Column( "Batch"')
    assert 'Try( tymDt << Delete Columns( "_tym_undo_order_" ) );\ntymResult = "ok";' in undo


def test_summarize_reads_only_the_columns_it_needs():
    from jmp_agent.service import CommandService
    class Recording(FakeTable):
        read = []

        def __getitem__(self, key):
            self.read.append(key)
            return super().__getitem__(key)

    t = runs_table()
    rec = Recording(t.name, t.columns, t.modeling)
    fake = FakeJmp(rec)
    out = CommandService(JmpBackend(Direct(), fake)).handle("summarize", {"columns": ["Temperature"], "group_by": ["Lot"]})
    assert [g["columns"]["Temperature"]["n"] for g in out["groups"]] == [1, 1]
    assert sorted(rec.read) == ["Lot", "Temperature"] and fake.writes == []


def test_open_report_runs_the_built_jsl_and_returns_the_window_title():
    from jmp_agent.service import CommandService

    class TitledJmp(FakeJmp):
        def run_jsl(self, script):
            if "Graph Builder(" in script:
                self.writes.append(script)
                path = re.search(r'Save Text File\( "([^"]+)"', script).group(1)
                with open(path, "w", encoding="utf-8") as fh:
                    fh.write("ok\nRuns - Graph Builder")
                return
            super().run_jsl(script)

    fake = TitledJmp(runs_table())
    out = CommandService(JmpBackend(Direct(), fake)).handle("open_report", {
        "schema": "jmp_report_v1", "report": "graph_builder", "chart": "scatter", "x": "Seq", "y": "Temperature"})
    assert out == {"ok": True, "report": "graph_builder", "chart": "scatter", "drawn": True,
                   "window_title": "Runs - Graph Builder", "table": "Runs"}
    assert 'Points( X, Y, Legend( 1 ) )' in fake.writes[0]


def test_open_report_jsl_failure_is_reported():
    from jmp_agent.service import CommandService
    fake = FakeJmp(runs_table(), fail_writes=True)
    with pytest.raises(AgentError) as err:
        CommandService(JmpBackend(Direct(), fake)).handle("open_report", {
            "schema": "jmp_report_v1", "report": "distribution", "columns": ["Lot"]})
    assert err.value.code == "jsl_failed" and "fake write failure" in err.value.message


def test_diagnose_reports_never_touches_the_users_table():
    fake = FakeJmp(runs_table())
    lines = JmpBackend(Direct(), fake).diagnose_reports()
    assert not any("FAILED" in x for x in lines), lines
    assert "Subset( All Rows" in fake.writes[0]
    for script in fake.writes[1:]:
        assert 'Data Table( "Runs" )' not in script and "Current Data Table()" not in script
    assert 'Close( Data Table( "ok" ), No Save )' in fake.writes[-1]

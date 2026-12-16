"""JmpBackend: the open JMP data table, from inside JMP's embedded Python.

Two channels into JMP, chosen to lean on as little of JMP's Python API as possible:

- JSL through ``jmp.run_jsl`` for everything about structure: table name, path, row
  count, each column's data type, modeling type and missing count, the selected
  columns, and every write (new column, data type, modeling type, Set Values). A JSL
  script cannot hand a value back to run_jsl, so each script writes its answer to a
  temp file inside a Try and Python reads it. Errors come back the same way.
- Python's ``jmp.current()`` for cell values, which only apply_plan and export need.
  Values are read exactly (no text round trip), so a column written back keeps its
  other values bit for bit.

Main thread: JMP's API is not documented as thread-safe, and the socket runs in a
background thread. Every JMP call therefore goes through MainThread: the socket thread
queues the call and waits; the Tymeline window's JSL timer calls ``pump()`` on JMP's
main thread a few times a second, which runs the queued calls.

Atomicity: the plan runs on an in-memory copy (ops.apply_plan), and only the columns
that changed are written. If a write fails, the columns already written are put back
and the new ones deleted.

Nothing here has run against JMP yet. ``diagnose()`` in jmp_entry reports what this
JMP offers, so a mismatch can be fixed from its output.
"""

from __future__ import annotations

import os
import queue
import tempfile
import threading
import time
import uuid
from typing import Any, Callable

from jmp_agent import ops, reports
from jmp_agent.jsl import jsl_number, jsl_str, table_ref
from jmp_agent.protocol import INTERNAL, JSL_FAILED, NO_TABLE, NOT_SUPPORTED, AgentError
from jmp_agent.table import CHARACTER, NUMERIC, Column, Table, is_missing

# How long the socket thread waits for JMP's main thread to run a call.
MAIN_THREAD_TIMEOUT = 90.0


class MainThread:
    """Runs callables on the thread that calls pump() (JMP's main thread)."""

    def __init__(self) -> None:
        self._jobs: "queue.Queue[_Job]" = queue.Queue()
        self._owner: int | None = None
        self.last_pump = 0.0

    def call(self, fn: Callable[[], Any], timeout: float = MAIN_THREAD_TIMEOUT) -> Any:
        if threading.current_thread() is threading.main_thread() or threading.get_ident() == self._owner:
            return fn()  # already on JMP's main thread: queueing would wait on ourselves
        job = _Job(fn)
        self._jobs.put(job)
        if not job.done.wait(timeout):
            job.abandoned = True
            raise AgentError(INTERNAL, "JMP did not run the request in time. Keep the Tymeline window open while the agent works.")
        if job.error is not None:
            raise job.error
        return job.result

    def pump(self, max_jobs: int = 8) -> int:
        """Run queued calls. Called on JMP's main thread by the window's timer."""
        self._owner = threading.get_ident()
        self.last_pump = time.monotonic()
        ran = 0
        while ran < max_jobs:
            try:
                job = self._jobs.get_nowait()
            except queue.Empty:
                break
            if not job.abandoned:
                job.run()
            ran += 1
        return ran


class _Job:
    def __init__(self, fn: Callable[[], Any]) -> None:
        self.fn = fn
        self.done = threading.Event()
        self.result: Any = None
        self.error: BaseException | None = None
        self.abandoned = False

    def run(self) -> None:
        try:
            self.result = self.fn()
        except BaseException as exc:  # noqa: BLE001 - handed back to the waiting thread
            self.error = exc
        finally:
            self.done.set()


class Direct:
    """No main-thread hop: for a JMP session driven from one thread, and for tests."""

    def call(self, fn: Callable[[], Any], timeout: float = MAIN_THREAD_TIMEOUT) -> Any:
        return fn()


# ── JSL text helpers ──────────────────────────────────────────────────────────


def jsl_values(col: Column) -> str:
    """Set Values argument: a matrix for numeric, a list for character."""
    if col.data_type == NUMERIC:
        return "[" + ", ".join(jsl_number(v) for v in col.values) + "]"
    return "{" + ", ".join(jsl_str("" if is_missing(v) else str(v)) for v in col.values) + "}"


# Reads the table's structure. Fields are tab-separated, one record per line:
#   T <name> <path> <n_rows> <n_cols>
#   C <name> <data type> <modeling type> <n missing>
#   S <selected column name>
_META_JSL = """
tymDt = {table};
tymOut = "T\\!t" || (tymDt << Get Name) || "\\!t" || Char( Try( tymDt << Get Path, "" ) ) || "\\!t" ||
    Char( N Rows( tymDt ) ) || "\\!t" || Char( N Cols( tymDt ) ) || "\\!n";
For( tymI = 1, tymI <= N Cols( tymDt ), tymI++,
    tymC = Column( tymDt, tymI );
    tymOut ||= "C\\!t" || (tymC << Get Name) || "\\!t" || Char( tymC << Get Data Type ) || "\\!t" ||
        Char( tymC << Get Modeling Type ) || "\\!t" || Char( Try( Col N Missing( tymC ), Try( N Missing( tymC << Get Values ), -1 ) ) ) || "\\!n";
);
tymSel = tymDt << Get Selected Columns;
For( tymI = 1, tymI <= N Items( tymSel ), tymI++,
    tymOut ||= "S\\!t" || (tymSel[tymI] << Get Name) || "\\!n";
);
tymResult = tymOut;
"""

# One stored number per line; "." for missing. Char( x, 24, ... ) is avoided on
# purpose: plain Char keeps full precision without padding.
_NUMBERS_JSL = """
tymDt = {table};
tymV = Column( tymDt, {column} ) << Get Values;
tymL = {};
For( tymI = 1, tymI <= N Rows( tymV ), tymI++, Insert Into( tymL, Char( tymV[tymI] ) ) );
tymResult = Concat Items( tymL, "\\!n" );
"""


class JmpBackend:
    """The JMP session. ``main`` decides which thread JMP calls run on."""

    def __init__(self, main: MainThread | Direct | None = None, jmp_module: Any = None) -> None:
        if jmp_module is None:
            try:
                import jmp as jmp_module  # type: ignore[import-not-found,no-redef]  # only inside JMP
            except ImportError as exc:
                raise RuntimeError("JmpBackend runs only inside JMP's embedded Python") from exc
        self._jmp = jmp_module
        self._main = main or Direct()
        self._tmp = tempfile.gettempdir()

    # ── TableBackend ──────────────────────────────────────────────────────

    def host_version(self) -> str:
        return str(getattr(self._jmp, "__version__", "") or "unknown")

    def current_table(self, name: str | None = None) -> Table:
        return self._main.call(lambda: self._read(name, value_columns=()))

    def apply_plan(self, plan: Any, table: str | None = None) -> tuple[Table, list[dict[str, Any]]]:
        plan_ops = ops.validate_plan(plan)
        for op in plan_ops:
            if op["op"] == "run_jsl":
                raise AgentError(NOT_SUPPORTED, "run_jsl is not enabled in this add-in")
        return self._main.call(lambda: self._apply(plan, plan_ops, table))

    def export(self, table: str | None, fmt: str) -> bytes:
        if fmt != "csv":
            raise AgentError(NOT_SUPPORTED, "only csv export is available for now")
        t = self._main.call(lambda: self._read(table, value_columns=None))
        return t.to_csv().encode("utf-8")

    def read_values(self, table: str | None, columns: list[str]) -> Table:
        return self._main.call(lambda: self._read(table, value_columns=tuple(columns)))

    def open_report(self, spec: dict[str, Any], table: str | None = None) -> dict[str, Any]:
        def run() -> dict[str, Any]:
            t = self._meta(table)
            title = self._jsl(reports.build_jsl(spec, t["name"])).strip()
            return {"drawn": True, "window_title": title, "table": t["name"]}
        return self._main.call(run)

    def diagnose_reports(self) -> list[str]:
        """Try each report template and the exact-sort JSL on a throwaway copy of the table.

        For Diagnostics: tells which of the unverified JSL forms this JMP accepts. The
        person's own table is never touched; the copy is closed without saving.
        """
        return self._main.call(self._diagnose_reports)

    def _diagnose_reports(self) -> list[str]:
        try:
            t = self._read(None, value_columns=())
        except AgentError as exc:
            return [f"reports: skipped ({exc.message})"]
        numeric = [c.name for c in t.columns if c.data_type == NUMERIC]
        try:
            copy = self._jsl(
                "tymCp = Current Data Table() << Subset( All Rows, Selected Columns Only( 0 ), Invisible );\n"
                'tymCp << Set Name( "_tym_diagnostics_" );\n'
                "tymResult = tymCp << Get Name;"
            ).strip()
        except AgentError as exc:
            return [f"reports: could not make a throwaway copy of the table: {exc.message}"]
        out = [f"reports (on an invisible copy, {copy!r}):"]
        checks: list[tuple[str, dict[str, Any], str]] = []
        if len(numeric) >= 2:
            checks.append(("graph_builder scatter + title", {"report": "graph_builder", "chart": "scatter",
                           "x": numeric[0], "y": numeric[1], "title": "Tymeline check"}, "tymGb"))
            checks.append(("graph_builder line_fit", {"report": "graph_builder", "chart": "line_fit",
                           "x": numeric[0], "y": numeric[1]}, "tymGb"))
        if numeric:
            checks.append(("graph_builder histogram", {"report": "graph_builder", "chart": "histogram", "x": numeric[0]}, "tymGb"))
        if t.columns:
            first = t.columns[0].name
            checks.append(("graph_builder bar (counts)", {"report": "graph_builder", "chart": "bar", "x": first}, "tymGb"))
            checks.append(("distribution", {"report": "distribution", "columns": [first], "title": "Tymeline check"}, "tymR"))
        for label, fields, var in checks:
            try:
                spec = reports.validate({"schema": reports.REPORT_SCHEMA, **fields}, t)
                script = reports.build_jsl(spec, copy) + f"Try( (({var} << Report) << Top Parent) << Close Window );\n"
                title = self._jsl(script).strip()
                out.append(f"  {label}: ok (window title {title!r})")
            except AgentError as exc:
                out.append(f"  {label}: FAILED {exc.code}: {exc.message}")
        try:
            ref = f"Data Table( {jsl_str(copy)} )"
            self._jsl(
                f"tymDt = {ref};\ntymN = N Rows( tymDt );\n"
                f"tymDt << New Column( {jsl_str(SORT_KEY_COL)}, Numeric, \"Continuous\", Formula( -Row() ) );\n"
                f"tymDt << Run Formulas;\nColumn( tymDt, {jsl_str(SORT_KEY_COL)} ) << Delete Formula;\n"
                f"tymDt << Sort( By( Column( tymDt, {jsl_str(SORT_KEY_COL)} ) ), Order( Ascending ), Replace Table );\n"
                f"tymDt << Delete Columns( {jsl_str(SORT_KEY_COL)} );\n"
                'tymResult = If( N Rows( tymDt ) == tymN, "ok", "row count changed" );'
            )
            out.append("  sort (Replace Table, by helper column): ok")
        except AgentError as exc:
            out.append(f"  sort (Replace Table, by helper column): FAILED {exc.code}: {exc.message}")
        try:
            self._jsl(f'Close( Data Table( {jsl_str(copy)} ), No Save );\ntymResult = "ok";')
        except AgentError as exc:
            out.append(f"  closing the copy failed: {exc.message}")
        return out

    # ── reading ───────────────────────────────────────────────────────────

    def _read(self, name: str | None, value_columns: tuple[str, ...] | None) -> Table:
        """Structure from JSL; values for ``value_columns`` (None = all) from Python."""
        meta = self._meta(name)
        n_rows = meta["n_rows"]
        wanted = None if value_columns is None else set(value_columns)
        dt = self._python_table(meta["name"]) if (wanted is None or wanted) else None
        columns = []
        for c in meta["columns"]:
            if dt is not None and (wanted is None or c["name"] in wanted) and c["data_type"] in (NUMERIC, CHARACTER):
                values = self._values(dt, c["name"], n_rows, c["data_type"], meta["name"])
            else:
                values = [None] * n_rows  # not needed; never written back
            columns.append(Column(c["name"], c["data_type"], c["modeling_type"], values, origin=c["name"]))
        t = Table(name=meta["name"], columns=columns, selected_columns=meta["selected"], document=meta["document"])
        return _MetaTable.wrap(t, meta)

    def _meta(self, name: str | None) -> dict[str, Any]:
        try:
            text = self._jsl(_META_JSL.replace("{table}", table_ref(name)))
        except AgentError as exc:
            if exc.code == JSL_FAILED:
                what = f"no data table named {name}" if name else "no data table is open in JMP"
                raise AgentError(NO_TABLE, f"{what} ({exc.message})") from exc
            raise
        out: dict[str, Any] = {"name": "", "document": "", "n_rows": 0, "columns": [], "selected": []}
        for line in text.splitlines():
            parts = line.split("\t")
            if parts[0] == "T" and len(parts) >= 5:
                out["name"], path = parts[1], parts[2]
                # JMP gives a Windows path on Windows and a POSIX one on macOS.
                out["document"] = path.replace("\\", "/").rsplit("/", 1)[-1] if path else parts[1]
                out["n_rows"] = _int(parts[3])
            elif parts[0] == "C" and len(parts) >= 5:
                out["columns"].append({
                    "name": parts[1], "data_type": parts[2], "modeling_type": parts[3], "n_missing": _int(parts[4]),
                })
            elif parts[0] == "S" and len(parts) >= 2:
                out["selected"].append(parts[1])
        if not out["name"]:
            raise AgentError(NO_TABLE, "no data table is open in JMP")
        return out

    def _python_table(self, name: str) -> Any:
        current = getattr(self._jmp, "current", None)
        dt = current() if callable(current) else None
        if dt is None:
            raise AgentError(NO_TABLE, "no data table is open in JMP")
        dt_name = str(getattr(dt, "name", "") or "")
        if dt_name and dt_name != name:
            raise AgentError(NO_TABLE, f"make {name} the current data table in JMP and try again")
        return dt

    def _values(self, dt: Any, column: str, n_rows: int, data_type: str, table: str = "") -> list[Any]:
        try:
            col = dt[column]
        except Exception as exc:  # noqa: BLE001
            raise AgentError(INTERNAL, f"could not read column {column} from JMP: {exc}") from exc
        try:
            try:
                raw = list(col)
            except TypeError:
                raw = [col[i] for i in range(n_rows)]
            if len(raw) != n_rows:
                raw = [col[i] for i in range(n_rows)]
        except (ValueError, OverflowError) as exc:
            # JMP's Python turns date/time-formatted numbers into datetime objects, and
            # fails on values it cannot convert ("year 0 is out of range"). The numbers
            # themselves are fine: read them through JSL instead.
            if data_type != NUMERIC:
                raise AgentError(INTERNAL, f"JMP's Python could not read column {column}: {exc}") from exc
            return self._numbers_by_jsl(table, column, n_rows)
        if data_type == NUMERIC:
            if any(not is_missing(v) and not isinstance(v, (int, float)) for v in raw):
                # datetime (or another type) for a date/time column: use JMP's numbers.
                return self._numbers_by_jsl(table, column, n_rows)
            return [None if is_missing(v) else float(v) for v in raw]
        return [None if is_missing(v) else str(v) for v in raw]

    def _numbers_by_jsl(self, table: str, column: str, n_rows: int) -> list[Any]:
        """A numeric column's stored values (dates as JMP seconds since 1904), via JSL."""
        text = self._jsl(_NUMBERS_JSL.replace("{table}", table_ref(table or None)).replace("{column}", jsl_str(column)))
        out: list[Any] = []
        for line in text.splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                out.append(None if line == "." else float(line))
            except ValueError:
                out.append(None)
        if len(out) != n_rows:
            raise AgentError(INTERNAL, f"read {len(out)} values from column {column}, expected {n_rows}")
        return out

    # ── writing ───────────────────────────────────────────────────────────

    def _apply(self, plan: Any, plan_ops: list[dict[str, Any]], name: str | None) -> tuple[Table, list[dict[str, Any]]]:
        before = self._read(name, value_columns=tuple(sorted(_value_columns(plan_ops))))
        after, results = ops.apply_plan(before, plan, run_jsl=None)

        steps, undo = _diff_to_jsl(before, after)
        if not steps:
            return after, results
        ref = table_ref(before.name)
        try:
            self._jsl("tymDt = " + ref + ";\n" + "\n".join(steps) + '\ntymResult = "ok";')
        except AgentError as exc:
            if undo:
                try:
                    self._jsl("tymDt = " + ref + ";\n" + "\n".join(undo) + '\ntymResult = "ok";')
                except AgentError:
                    pass
            raise AgentError(exc.code, f"JMP refused the change, nothing was kept: {exc.message}") from exc
        return after, results

    # ── JSL ───────────────────────────────────────────────────────────────

    def _jsl(self, body: str) -> str:
        """Run JSL that sets tymResult; return it. JSL errors raise jsl_failed."""
        path = os.path.join(self._tmp, f"tymeline-jsl-{uuid.uuid4().hex}.txt")
        script = (
            "Names Default To Here( 1 );\n"
            "Try(\n"
            f"{body}\n"
            f"  Save Text File( {jsl_str(path)}, \"ok\\!n\" || Char( tymResult ) ),\n"
            f"  Save Text File( {jsl_str(path)}, \"err\\!n\" || Char( exception_msg ) )\n"
            ");\n"
        )
        try:
            self._jmp.run_jsl(script)
            try:
                with open(path, encoding="utf-8", errors="replace") as fh:
                    text = fh.read()
            except OSError as exc:
                raise AgentError(INTERNAL, "JMP ran the script but wrote no answer") from exc
        finally:
            try:
                os.remove(path)
            except OSError:
                pass
        status, _, rest = text.partition("\n")
        if status.strip() != "ok":
            raise AgentError(JSL_FAILED, rest.strip()[:500] or "JSL failed")
        return rest


class _MetaTable(Table):
    """A Table whose missing counts come from JMP when values were not read."""

    _hint: dict[str, int]

    @classmethod
    def wrap(cls, t: Table, meta: dict[str, Any]) -> "_MetaTable":
        out = cls(name=t.name, columns=t.columns, selected_columns=t.selected_columns, document=t.document)
        out._hint = {c["name"]: c["n_missing"] for c in meta["columns"]}
        out._read_values = {c.name for c in t.columns if any(v is not None for v in c.values)}
        return out

    def snapshot(self, only: list[str] | None = None) -> dict[str, Any]:
        snap = super().snapshot(only)
        origin = {c.name: c.origin for c in self.columns}
        for c in snap["columns"]:
            o = origin.get(c["name"])
            if o is not None and o not in getattr(self, "_read_values", set()) and o in self._hint:
                c["n_missing"] = self._hint[o]
        return snap


def _value_columns(plan_ops: list[dict[str, Any]]) -> set[str]:
    """Columns (by their name in JMP before the plan) whose values the plan needs.

    Walks the ops in order so a name an earlier rename_column introduced maps back
    to the column's name in JMP. sort_table needs only its keys: JMP moves every
    column itself when it sorts (see _diff_to_jsl). delete_column needs the deleted
    column's values, to put it back if the write fails.
    """
    to_jmp: dict[str, str] = {}
    needed: set[str] = set()

    def need(name: Any) -> None:
        if isinstance(name, str):
            needed.add(to_jmp.get(name, name))

    for op in plan_ops:
        if op["op"] == "rename_column":
            old, new = op["column"], op["new_name"].strip()
            to_jmp[new] = to_jmp.pop(old, old)
            continue
        need(op.get("column"))
        need(op.get("order_by"))
        for g in op.get("group_by") or []:
            need(g)
        for k in op.get("by") or []:
            if isinstance(k, dict):
                need(k.get("column"))
    return needed


GUARD_COL = "_tym_undo_order_"
SORT_KEY_COL = "_tym_sort_key_"


def _diff_to_jsl(before: Table, after: Table) -> tuple[list[str], list[str]]:
    """JSL that turns ``before`` into ``after``, and JSL that undoes it.

    Columns are matched by Column.origin (their name in JMP before the plan), so
    renames, deletes and reused names line up. The script runs, in order:

    1. a guard column 1..n, only when rows move, so the undo can restore row order;
    2. deletes (by the JMP name), before renames, so a freed name can be reused;
    3. renames, through temporary names when one column takes another's old name;
    4. new columns and value / data type / modeling type writes, compared row by
       row in the ORIGINAL row order (after's values are un-sorted first);
    5. the sort, applied once at the end: each row's target position goes into a
       helper column and JMP sorts by it, so JMP's order is exactly ops.sort_table's
       (stable, missing last) whatever JMP's own rules are;
    6. the guard column is deleted.
    The undo runs the reverse. A deleted column comes back at the end of the table,
    without its formula or column properties: only its name, types and values.
    """
    steps: list[str] = []
    undo: list[str] = []  # built in step order, reversed at the end
    n = before.n_rows
    row_order = after.row_order
    moved = row_order is not None and row_order != list(range(n))

    def unsorted(values: list[Any]) -> list[Any]:
        if not moved:
            return values
        out: list[Any] = [None] * n
        for i, r in enumerate(row_order):  # type: ignore[arg-type]
            out[r] = values[i]
        return out

    if moved:
        g = f"Column( tymDt, {jsl_str(GUARD_COL)} )"
        steps.append(
            f"tymDt << New Column( {jsl_str(GUARD_COL)}, Numeric, \"Ordinal\", Formula( Row() ) );\n"
            f"tymDt << Run Formulas;\n{g} << Delete Formula;"
        )
        undo.append(f"Try( tymDt << Delete Columns( {jsl_str(GUARD_COL)} ) );")

    survivors = {c.origin for c in after.columns if c.origin is not None}
    for old in before.columns:
        if old.name in survivors:
            continue
        steps.append(f"tymDt << Delete Columns( {jsl_str(old.name)} );")
        undo.append(
            f"Try( tymDt << New Column( {jsl_str(old.name)}, {old.data_type}, {jsl_str(old.modeling_type)} );\n"
            f"  Column( tymDt, {jsl_str(old.name)} ) << Set Values( {jsl_values(old)} ) );"
        )

    renamed = [(c.origin, c.name) for c in after.columns if c.origin is not None and c.origin != c.name]
    if renamed:
        direct = not any(new in survivors for _, new in renamed)
        hops = [renamed] if direct else [
            [(o, f"_tym_rename_{i}_") for i, (o, _) in enumerate(renamed)],
            [(f"_tym_rename_{i}_", new) for i, (_, new) in enumerate(renamed)],
        ]
        for hop in hops:
            for src, dst in hop:
                steps.append(f"Column( tymDt, {jsl_str(src)} ) << Set Name( {jsl_str(dst)} );")
                undo.append(f"Try( Column( tymDt, {jsl_str(dst)} ) << Set Name( {jsl_str(src)} ) );")

    for col in after.columns:
        ref = f"Column( tymDt, {jsl_str(col.name)} )"
        values = unsorted(col.values)
        if col.origin is None:
            new = Column(col.name, col.data_type, col.modeling_type, values)
            steps.append(
                f"tymDt << New Column( {jsl_str(col.name)}, {col.data_type}, {jsl_str(col.modeling_type)} );\n"
                f"{ref} << Set Values( {jsl_values(new)} );"
            )
            undo.append(f"Try( tymDt << Delete Columns( {jsl_str(col.name)} ) );")
            continue
        old = before.column(col.origin)
        assert old is not None
        changed_type = old.data_type != col.data_type
        changed_mod = old.modeling_type != col.modeling_type
        changed_values = _norm(old.values) != _norm(values)
        if not (changed_type or changed_mod or changed_values):
            continue
        if changed_type:
            steps.append(f"{ref} << Data Type( {col.data_type} );")
            undo.append(f"Try( {ref} << Data Type( {old.data_type} ) );")
        if changed_values:
            steps.append(f"{ref} << Set Values( {jsl_values(Column(col.name, col.data_type, '', values))} );")
            undo.append(f"Try( {ref} << Set Values( {jsl_values(old)} ) );")
        if changed_mod or changed_type:
            steps.append(f"{ref} << Set Modeling Type( {jsl_str(col.modeling_type)} );")
            undo.append(f"Try( {ref} << Set Modeling Type( {jsl_str(old.modeling_type)} ) );")

    if moved:
        target = [0] * n
        for i, r in enumerate(row_order):  # type: ignore[arg-type]
            target[r] = i + 1
        k = f"Column( tymDt, {jsl_str(SORT_KEY_COL)} )"
        steps.append(
            f"tymDt << New Column( {jsl_str(SORT_KEY_COL)}, Numeric, \"Continuous\" );\n"
            f"{k} << Set Values( [{', '.join(str(t) for t in target)}] );\n"
            f"tymDt << Sort( By( {k} ), Order( Ascending ), Replace Table );\n"
            f"tymDt << Delete Columns( {jsl_str(SORT_KEY_COL)} );"
        )
        # Undo of the sort runs first: rows go back to the original order (by the
        # guard column) before any value is restored.
        undo.append(f"Try( tymDt << Sort( By( Column( tymDt, {jsl_str(GUARD_COL)} ) ), Order( Ascending ), Replace Table ) );")
        undo.append(f"Try( tymDt << Delete Columns( {jsl_str(SORT_KEY_COL)} ) );")
        steps.append(f"tymDt << Delete Columns( {jsl_str(GUARD_COL)} );")

    undo.reverse()
    return steps, undo


def _norm(values: list[Any]) -> list[Any]:
    return [None if is_missing(v) else v for v in values]


def _int(text: str) -> int:
    try:
        return int(float(text))
    except ValueError:
        return 0


__all__ = ["JmpBackend", "MainThread", "Direct", "jsl_number", "jsl_str", "jsl_values", "table_ref"]

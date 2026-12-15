"""Where the data table lives.

MemoryBackend holds Table objects in Python. It backs the tests and `jmp-agent run
--demo`, and it is the reference for what JmpBackend must do.

JmpBackend, the real one inside JMP's embedded Python, lives in jmp_host.py.
"""

from __future__ import annotations

from typing import Any, Protocol

from jmp_agent import ops, reports
from jmp_agent.protocol import NO_TABLE, NOT_SUPPORTED, AgentError
from jmp_agent.table import Table


class TableBackend(Protocol):
    def host_version(self) -> str: ...

    def current_table(self, name: str | None = None) -> Table:
        """The named table, or JMP's current one. Raises AgentError(no_table)."""
        ...

    def apply_plan(self, plan: Any, table: str | None = None) -> tuple[Table, list[dict[str, Any]]]:
        """Apply a jmp_ops_v1 plan atomically. Returns (table after, per-op results)."""
        ...

    def export(self, table: str | None, fmt: str) -> bytes: ...

    def read_values(self, table: str | None, columns: list[str]) -> Table:
        """The table with values read for ``columns`` (others may be left empty)."""
        ...

    def open_report(self, spec: dict[str, Any], table: str | None = None) -> dict[str, Any]:
        """Open a validated jmp_report_v1 report. Returns at least drawn, window_title, table."""
        ...


class MemoryBackend:
    """Tables in memory. The first table added is current until another is selected."""

    def __init__(self, *tables: Table) -> None:
        self._tables: dict[str, Table] = {}
        self._current: str | None = None
        for t in tables:
            self.add(t)

    def add(self, table: Table, make_current: bool = False) -> None:
        self._tables[table.name] = table
        if self._current is None or make_current:
            self._current = table.name

    def host_version(self) -> str:
        return "memory"

    def current_table(self, name: str | None = None) -> Table:
        key = name or self._current
        if not key or key not in self._tables:
            raise AgentError(NO_TABLE, f"no data table named {name}" if name else "no data table is open")
        return self._tables[key]

    def apply_plan(self, plan: Any, table: str | None = None) -> tuple[Table, list[dict[str, Any]]]:
        before = self.current_table(table)
        after, results = ops.apply_plan(before, plan, run_jsl=None)
        self._tables[after.name] = after  # swap only after every op succeeded
        return after, results

    def export(self, table: str | None, fmt: str) -> bytes:
        t = self.current_table(table)
        if fmt != "csv":
            raise AgentError(NOT_SUPPORTED, "only csv export is available outside JMP")
        return t.to_csv().encode("utf-8")

    def read_values(self, table: str | None, columns: list[str]) -> Table:
        return self.current_table(table)

    def open_report(self, spec: dict[str, Any], table: str | None = None) -> dict[str, Any]:
        """A dry run: builds the JSL JMP would run and returns it instead."""
        t = self.current_table(table)
        script = reports.build_jsl(spec, t.name)
        return {"drawn": False, "window_title": "", "table": t.name, "jsl": script}

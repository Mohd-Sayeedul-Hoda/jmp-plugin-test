"""CommandService: turns hub commands into backend calls and replies.

Payload and reply shapes follow the JMPDesktop capability manifest
(tymeline-integration-srv pkg/services/plugingateway/capabilities_jmp.go).
"""

from __future__ import annotations

import base64
import hashlib
from typing import Any, Callable

from jmp_agent import reports, stats
from jmp_agent.backend import TableBackend
from jmp_agent.protocol import (
    APPLY_PLAN,
    BAD_REQUEST,
    CAD_KIND,
    COLUMN_NOT_FOUND,
    EXPORT,
    EXPORT_MAX_BYTES,
    EXTRACT,
    GET_STATUS,
    NO_TABLE,
    NOT_SUPPORTED,
    OPEN_REPORT,
    SUMMARIZE,
    TOO_LARGE,
    AgentError,
)
from jmp_agent.version import PLUGIN_VERSION

EXPORT_FORMATS = ("csv", "jmp")


class CommandService:
    def __init__(self, backend: TableBackend, connected: Callable[[], bool] = lambda: True) -> None:
        self._backend = backend
        self._connected = connected

    def handle(self, command: str, payload: Any) -> dict[str, Any]:
        """Run one command. Raises AgentError for anything reported as an error frame."""
        args = payload if isinstance(payload, dict) else {}
        if payload is not None and not isinstance(payload, dict):
            raise AgentError(BAD_REQUEST, f"{command} payload must be a JSON object")
        if command == GET_STATUS:
            return self.get_status()
        if command == EXTRACT:
            return self.extract(_opt_str(args, "table"), _opt_str_list(args, "columns"))
        if command == APPLY_PLAN:
            return self.apply_plan(args)
        if command == EXPORT:
            return self.export(_opt_str(args, "table"), _opt_str(args, "format") or "csv")
        if command == SUMMARIZE:
            return self.summarize(args)
        if command == OPEN_REPORT:
            return self.open_report(args)
        raise AgentError(NOT_SUPPORTED, f"the JMP add-in does not support {command}")

    def get_status(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "cad_kind": CAD_KIND,
            "connected": self._connected(),
            "plugin_version": PLUGIN_VERSION,
            "jmp_version": self._backend.host_version(),
        }
        try:
            t = self._backend.current_table()
        except AgentError as exc:
            if exc.code not in (NO_TABLE, NOT_SUPPORTED):
                raise
            out.update({"table": "", "n_rows": 0, "n_cols": 0, "columns": [], "selected_columns": [], "document": ""})
            return out
        out.update(t.snapshot())
        out["document"] = t.document
        return out

    def extract(self, table: str | None, columns: list[str] | None) -> dict[str, Any]:
        t = self._backend.current_table(table)
        for name in columns or []:
            if not t.has(name):
                raise AgentError(COLUMN_NOT_FOUND, f"no column named {name}")
        return t.snapshot(columns)

    def apply_plan(self, plan: dict[str, Any]) -> dict[str, Any]:
        table = plan.get("table")
        if table is not None and not isinstance(table, str):
            raise AgentError(BAD_REQUEST, "table must be a string")
        body = {k: v for k, v in plan.items() if k in ("schema", "ops")}
        after, results = self._backend.apply_plan(body, table or None)
        out = after.snapshot()
        out.update({"ok": True, "applied": len(results), "results": results})
        if isinstance(plan.get("plan_id"), str):
            out["plan_id"] = plan["plan_id"]
        return out

    def summarize(self, args: dict[str, Any]) -> dict[str, Any]:
        _check_fields(SUMMARIZE, args, set(stats.SUMMARIZE_FIELDS))
        table = _opt_str(args, "table")
        columns = _opt_str_list(args, "columns")
        if not columns:
            raise AgentError(BAD_REQUEST, "columns is required: a list of 1 to 50 column names")
        group_by = _opt_str_list(args, "group_by") or []
        max_groups = args.get("max_groups", stats.DEFAULT_MAX_GROUPS)
        if isinstance(max_groups, bool) or not isinstance(max_groups, int):
            raise AgentError(BAD_REQUEST, "max_groups must be an integer")
        t = self._backend.read_values(table, list(dict.fromkeys(columns + group_by)))
        return stats.summarize(t, columns, group_by, max_groups)

    def open_report(self, args: dict[str, Any]) -> dict[str, Any]:
        table = _opt_str(args, "table")
        t = self._backend.current_table(table)
        spec = reports.validate(args, t)
        out = self._backend.open_report(spec, table)
        reply: dict[str, Any] = {"ok": True, "report": spec["report"]}
        if "chart" in spec:
            reply["chart"] = spec["chart"]
        reply.update(out)
        return reply

    def export(self, table: str | None, fmt: str) -> dict[str, Any]:
        if fmt not in EXPORT_FORMATS:
            raise AgentError(BAD_REQUEST, f"format must be one of {', '.join(EXPORT_FORMATS)}")
        data = self._backend.export(table, fmt)
        if len(data) > EXPORT_MAX_BYTES:
            raise AgentError(TOO_LARGE, f"export is {len(data)} bytes; the inline limit is {EXPORT_MAX_BYTES}")
        name = self._backend.current_table(table).name
        return {
            "table": name,
            "format": fmt,
            "size_bytes": len(data),
            "sha256": hashlib.sha256(data).hexdigest(),
            "content_base64": base64.b64encode(data).decode("ascii"),
        }


def _check_fields(command: str, args: dict[str, Any], allowed: set[str]) -> None:
    unknown = set(args) - allowed
    if unknown:
        raise AgentError(BAD_REQUEST, f"{command}: unknown field(s) {', '.join(sorted(unknown))}; allowed: {', '.join(sorted(allowed))}")


def _opt_str(args: dict[str, Any], key: str) -> str | None:
    v = args.get(key)
    if v is None or v == "":
        return None
    if not isinstance(v, str):
        raise AgentError(BAD_REQUEST, f"{key} must be a string")
    return v


def _opt_str_list(args: dict[str, Any], key: str) -> list[str] | None:
    v = args.get(key)
    if v is None:
        return None
    if not isinstance(v, list) or not all(isinstance(x, str) for x in v):
        raise AgentError(BAD_REQUEST, f"{key} must be a list of strings")
    return v

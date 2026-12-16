"""agent_ws_v1 wire constants and the plugin error type.

Frame shapes mirror tymeline-integration-srv pkg/services/plugingateway/envelope.go.
The server is the authority: if they drift, fix this file.
"""

from __future__ import annotations

from typing import Any

PROTOCOL_VERSION = "agent_ws_v1"
OPS_SCHEMA = "jmp_ops_v1"
REPORT_SCHEMA = "jmp_report_v1"  # same value as reports.REPORT_SCHEMA
# What hello advertises: open_report needs jmp_report_v1, apply_plan jmp_ops_v1.
SUPPORTED_SCHEMAS = (OPS_SCHEMA, REPORT_SCHEMA)
CAD_KIND = "jmp"
TOKEN_ID_HEADER = "X-Tymeline-Token-Id"

# Frame types.
RESPONSE = "response"
ERROR = "error"
EVENT = "event"
PING = "ping"
PONG = "pong"
EVENT_HELLO = "hello"

# Agent chat events (agent_ws_v1). The plugin sends agent_request and agent_cancel;
# the backend answers with agent_progress (zero or more) and one agent_reply.
EVENT_AGENT_REQUEST = "agent_request"
EVENT_AGENT_CANCEL = "agent_cancel"
EVENT_AGENT_PROGRESS = "agent_progress"
EVENT_AGENT_REPLY = "agent_reply"

# Commands the JMP manifest advertises. Anything else answers not_supported.
GET_STATUS = "get_status"
EXTRACT = "extract"
APPLY_PLAN = "apply_plan"
EXPORT = "export"
SUMMARIZE = "summarize"
OPEN_REPORT = "open_report"
COMMANDS = frozenset({GET_STATUS, EXTRACT, APPLY_PLAN, EXPORT, SUMMARIZE, OPEN_REPORT})

# Error codes. The shared ones come from envelope.go; the JMP ones from
# capabilities_jmp.go. They pass through the hub unchanged.
BAD_REQUEST = "bad_request"
NOT_SUPPORTED = "not_supported"
INTERNAL = "internal_error"
NO_TABLE = "no_table"
COLUMN_NOT_FOUND = "column_not_found"
JSL_FAILED = "jsl_failed"
TOO_LARGE = "too_large"

# export returns at most this many bytes inline (JMPExportMaxBytes on the server).
EXPORT_MAX_BYTES = 8 * 1024 * 1024
MAX_INBOUND_MESSAGE_BYTES = 32 * 1024 * 1024


class AgentError(Exception):
    """A failure reported to the hub as a type=error frame."""

    def __init__(self, code: str, message: str = "") -> None:
        super().__init__(message or code)
        self.code = code
        self.message = message

    def payload(self) -> dict[str, Any]:
        out: dict[str, Any] = {"error": self.code}
        if self.message:
            out["message"] = self.message
        return out

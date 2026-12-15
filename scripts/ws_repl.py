#!/usr/bin/env python3
"""Local test gateway with a REPL for the JMP add-in. No LLM, no Go backend.

JMP dials out and this script listens, the same way as the AutoCAD and FreeCAD
gateway scripts. Once the add-in connects, you type commands here and they go
straight to JMP over agent_ws_v1 (get_status / extract / apply_plan / export /
summarize / open_report).

Run it on the same PC as JMP. The add-in only trusts loopback or *.tymeline.app,
so 127.0.0.1 is the simple path (no port forwarding):

    pip install websockets
    python scripts/ws_repl.py              # listens on 127.0.0.1:9800, secret "dev"

In JMP: open a data table, then Add-Ins > Tymeline > Open Tymeline Agent > Local test.
"Local test" points at ws://127.0.0.1:9800/... with secret "dev", which is this
script's default. For another port or secret, paste the TYM1 key this script
prints and click Connect.

Chat with an LLM (any OpenAI-compatible /v1 endpoint, e.g. a Modal vLLM server):

    # PowerShell (cmd.exe: set NAME=value)
    $env:MODAL_PROXY_TOKEN_ID="wk-..."        # sent as Authorization: Bearer <id>.<secret>
    $env:MODAL_PROXY_TOKEN_SECRET="ws-..."
    python scripts/ws_repl.py

The model URL defaults to DEFAULT_LLM_BASE_URL below; change it with LLM_BASE_URL or
--base-url. LLM_MODEL picks the model (default DEFAULT_LLM_MODEL). LLM_API_KEY, if set,
is sent as the Bearer token instead. MODAL_AUTH_HEADERS=1 sends Modal-Key / Modal-Secret
headers instead, for Modal endpoints that use those.

Then type in the JMP window's chat box and click Send: the model answers there and
works on the table through get_status / extract / apply_plan, opens charts through
open_report (draw_chart, distribution) and reads numbers through summarize
(summary_stats). Plain text typed at the jmp> prompt goes to the same model. The model
sees column information and summary statistics, not row values.

Without credentials (or with --no-llm), a chat message from JMP just shows up here
and you answer it yourself with `reply <text>`.

Type `help` at the prompt for the command list.
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import json
import os
import re
import shlex
import sys
import threading
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path
from typing import Any

try:
    from websockets.asyncio.server import ServerConnection, serve
except ImportError as ex:  # pragma: no cover
    raise SystemExit(f"Missing dependency: pip install websockets  ({ex})") from ex

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 9800
DEFAULT_SECRET = "dev"
# Same path as the add-in's "Local test" token (pairing.LOCAL_TEST_URL). Any path is accepted.
CONNECT_PATH = "/v1/plugin/connect"
OPS_SCHEMA = "jmp_ops_v1"
HELLO_TIMEOUT_S = 20.0
COMMAND_TIMEOUT_S = 120.0
MAX_MESSAGE_BYTES = 32 * 1024 * 1024
DEFAULT_LLM_BASE_URL = "https://hodamohdsayeedul--ep-deepseek-v4-1-flash-server.us-west.modal.direct/v1"
DEFAULT_LLM_MODEL = "deepseek-ai/DeepSeek-V4.1-Flash"

HELP = """\
Commands (sent to the JMP add-in):
  status                              get_status: JMP version, current table, columns
  extract [COL ...]                   column info for the current table (all, or just these)
  order [NAME]                        apply_plan create_order (default column _OrigOrder_)
  fill COL [backward|forward|nearest] [by=COL1,COL2] [order=COL]
                                      apply_plan fill_missing
  numeric COL [rate=1] [threshold=1] [int]
                                      apply_plan to_numeric (int = allow_int 1)
  apply JSON                          apply_plan with a list of ops, or a whole plan object
                                        apply [{"op":"create_order"},{"op":"fill_missing","column":"Temperature"}]
  export [FILE]                       export CSV; prints the first lines, or saves to FILE
  raw COMMAND [JSON]                  send any command with any payload (to test errors), e.g.
                                        raw summarize {"columns":["Temperature"],"group_by":["Lot"]}
                                        raw open_report {"schema":"jmp_report_v1","report":"graph_builder","chart":"histogram","x":"Temperature"}
  ping                                app-level ping; the add-in should answer pong
LLM (when Modal proxy tokens or LLM_API_KEY are set):
  any other text, or ask TEXT         send it to the model; it drives JMP with tools
  clear                               forget the conversation
  The JMP window's chat box goes to the model too.
Chat by hand (no LLM, or to override it):
  reply TEXT                          answer the latest agent_request (ok)
  fail TEXT                           answer it with an error
  progress TEXT                       send an agent_progress line
Other:
  hello                               print the add-in's hello again
  token                               print the TYM1 key for this gateway
  help | quit
"""


def make_token(url: str, secret: str, token_id: str = "local-test", display: str = "local REPL") -> str:
    """TYM1 key, same encoding as jmp_agent.pairing.make_token."""
    body = {"url": url, "token_id": token_id, "secret": secret, "display": display}
    raw = json.dumps(body, separators=(",", ":")).encode("utf-8")
    return "TYM1." + base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def say(text: str) -> None:
    # Background lines land while input() waits; a leading newline keeps them readable.
    print(f"\n{text}", flush=True)


class Gateway:
    """Accepts one JMP add-in at a time. Commands wait for the reply with the same id."""

    def __init__(self, host: str, port: int, secret: str) -> None:
        self.host, self.port, self.secret = host, port, secret
        self.loop = asyncio.new_event_loop()
        self.ws: ServerConnection | None = None
        self.hello: dict[str, Any] | None = None
        self.last_request_id = ""
        self.agent: Agent | None = None
        self.connected = threading.Event()
        self._pending: dict[str, asyncio.Future[dict[str, Any]]] = {}
        self._started = threading.Event()
        self._error: BaseException | None = None

    # ── server thread ─────────────────────────────────────────────────────

    def start(self) -> None:
        threading.Thread(target=self._run, name="jmp-gateway", daemon=True).start()
        self._started.wait()
        if self._error is not None:
            raise SystemExit(f"Could not listen on {self.host}:{self.port}: {self._error}")

    def _run(self) -> None:
        asyncio.set_event_loop(self.loop)
        self.loop.run_until_complete(self._serve())

    async def _serve(self) -> None:
        try:
            async with serve(self._handler, self.host, self.port, max_size=MAX_MESSAGE_BYTES, ping_interval=None):  # the add-in answers pings only when JMP polls it
                self._started.set()
                await asyncio.Future()
        except OSError as exc:
            self._error = exc
            self._started.set()

    async def _handler(self, ws: ServerConnection) -> None:
        headers = ws.request.headers if ws.request else {}
        auth = str(headers.get("Authorization", "") or "")
        if auth != f"Bearer {self.secret}":
            say(f"Refused a connection: wrong secret (expected Bearer {self.secret!r}).")
            await ws.close(code=4401, reason="unauthorized")
            return
        if self.ws is not None:
            say("Refused a second connection: an add-in is already connected.")
            await ws.close(code=1000, reason="already connected")
            return
        self.ws = ws
        path = ws.request.path if ws.request else "?"
        say(f"Add-in connecting on {path} (token id {headers.get('X-Tymeline-Token-Id', '?')}) ...")
        try:
            async for raw in ws:
                self._on_frame(raw)
        except Exception as exc:  # noqa: BLE001 - report and keep listening
            say(f"Connection error: {exc}")
        finally:
            self.ws = None
            self.hello = None
            self.connected.clear()
            for fut in self._pending.values():
                if not fut.done():
                    fut.set_exception(ConnectionError("JMP add-in disconnected"))
            say("JMP add-in disconnected. Waiting for it to reconnect ...")

    def _on_frame(self, raw: str | bytes) -> None:
        try:
            frame = json.loads(raw)
        except (TypeError, ValueError):
            say(f"<< (not JSON) {raw!r:.200}")
            return
        if not isinstance(frame, dict):
            return
        kind, event = frame.get("type"), frame.get("event")
        payload = frame.get("payload") if isinstance(frame.get("payload"), dict) else {}
        if kind == "event" and event == "hello":
            self.hello = payload
            self.connected.set()
            say(
                f"Connected: cad_kind={payload.get('cad_kind')!r} jmp={payload.get('jmp_version')!r} "
                f"plugin={payload.get('plugin_version')!r} document={payload.get('document')!r}\n"
                "Type `status` to start, `help` for commands."
            )
            return
        if kind == "event" and event == "agent_request":
            self.last_request_id = str(payload.get("request_id") or "")
            prompt = str(payload.get("prompt") or "")
            if self.agent is not None:
                say(f"JMP chat says: {prompt!r}  -> asking the model")
                rid = self.last_request_id
                threading.Thread(target=self.agent.turn, args=(prompt, rid), daemon=True).start()
            else:
                say(f"JMP chat says: {prompt!r}\n  (answer with `reply <text>`; request {self.last_request_id[:8]})")
            return
        if kind == "event" and event == "agent_cancel":
            say(f"JMP pressed Stop (request {str(payload.get('request_id'))[:8]}).")
            if self.agent is not None:
                self.agent.cancel.set()
            return
        if kind == "pong":
            say("<< pong")
            return
        fut = self._pending.get(str(frame.get("id") or ""))
        if fut is not None and not fut.done():
            fut.set_result(frame)
            return
        say(f"<< (unexpected) {json.dumps(frame)[:500]}")

    async def _request(self, command: str, payload: dict[str, Any]) -> dict[str, Any]:
        ws = self.ws
        if ws is None:
            raise ConnectionError("no add-in connected")
        rid = uuid.uuid4().hex
        fut: asyncio.Future[dict[str, Any]] = self.loop.create_future()
        self._pending[rid] = fut
        try:
            await ws.send(json.dumps({"id": rid, "type": command, "payload": payload}))
            return await asyncio.wait_for(fut, COMMAND_TIMEOUT_S)
        finally:
            self._pending.pop(rid, None)

    async def _send(self, frame: dict[str, Any]) -> None:
        ws = self.ws
        if ws is None:
            raise ConnectionError("no add-in connected")
        await ws.send(json.dumps(frame))

    # ── called from the REPL thread ───────────────────────────────────────

    def call(self, command: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
        fut = asyncio.run_coroutine_threadsafe(self._request(command, payload or {}), self.loop)
        return fut.result(COMMAND_TIMEOUT_S + 5)

    def send(self, frame: dict[str, Any]) -> None:
        asyncio.run_coroutine_threadsafe(self._send(frame), self.loop).result(10)


# ── LLM agent ─────────────────────────────────────────────────────────────

# Same rules as autocad-agent-backend internal/prompt/system_jmp.md (copied; keep in step).
SYSTEM_PROMPT = """You are a data-preparation and analysis agent working on a live JMP data table through a plugin.
You can read the table's column information, get summary statistics, open charts and Distribution reports
in JMP for the person to see, and change the table by submitting one operations plan.
You never change the table any other way, and you never write JSL. This is not AutoCAD and not KiCad.

## Your tools

- get_status() -> the open table: name, row and column counts, columns, selected columns, JMP version.
- extract(table?, columns?) -> column metadata: name, data_type (Numeric or Character),
  modeling_type (Continuous, Nominal or Ordinal) and n_missing.
- summary_stats(columns, group_by?, max_groups?, table?) -> numbers computed in JMP: for Numeric columns
  n, n_missing, mean, std, min, q1, median, q3, max; for Character columns n, n_missing, n_levels and the
  most frequent values. group_by (up to 2 columns) gives one set per group.
- draw_chart(chart, x, y?, color?, overlay?, group_x?, group_y?, wrap?, summary?, title?, table?) -> opens a
  Graph Builder window in JMP. The person sees it; you get its window title back.
- distribution(columns, by?, stack?, title?, table?) -> opens JMP's Distribution report for 1 to 20 columns.
- apply_plan(ops) -> executes one jmp_ops_v1 plan (pass the ops list; the schema is added for you). The plan is atomic: if one op fails, nothing changes.

## Charts (draw_chart)

| chart | x | y |
|---|---|---|
| scatter, smoother, line_fit | Numeric | Numeric |
| line | any (usually time or sequence) | Numeric |
| bar | any (best Nominal or Ordinal) | Numeric, optional: no y = counts; summary mean (default), sum, n or median |
| box | any (categorical recommended) | Numeric |
| histogram | Numeric | none |

color, overlay, group_x, group_y and wrap take any column. wrap cannot be used with group_x.
Each role needs a different column. smoother adds a smooth curve, line_fit a straight fitted line.

## Ops (jmp_ops_v1)

- create_order {order_col_name?} -> adds a column numbering the rows 1..n in their current order.
  Default name "_OrigOrder_". Add it before sorting if the person may want the original order back.
- fill_missing {column, direction?, group_by?, order_by?} -> fills empty cells in one column.
  * backward (default): copy the nearest earlier non-missing value (carry the last value forward).
  * forward: copy the nearest later non-missing value.
  * nearest: the closer of the two; a tie takes the earlier one.
  Rows are visited in order_by order, separately within each group_by group. Values never cross groups.
  A cell with no donor in that direction stays empty.
- to_numeric {column, sample_rate?, change_threshold?, allow_int?} -> turns a Character column into Numeric
  when at least change_threshold (default 1 = all) of the sampled values are numbers. Values that are not
  numbers become missing. allow_int 1 keeps whole-number columns Ordinal.
- rename_column {column, new_name} -> renames a column. The new name must not be taken (names are
  case-sensitive). Later ops in the same plan use the new name.
- delete_column {column} -> removes a column. Never the last one.
- set_modeling_type {column, modeling_type} -> Continuous, Ordinal or Nominal. A Character column can only be
  Nominal or Ordinal (convert it with to_numeric first).
- sort_table {by: [{column, order?}]} -> sorts all rows by 1 to 5 keys, order ascending (default) or
  descending. Stable: ties keep their order. Missing values sort last in both directions.

Example plan:
{"schema": "jmp_ops_v1", "ops": [
  {"op": "create_order"},
  {"op": "fill_missing", "column": "Temperature", "direction": "backward", "group_by": ["Lot"], "order_by": "Seq"}
]}

## How to work

1. Call get_status() first.
2. Use only column names you have read. Never invent one. Names are case-sensitive.
3. If the request is ambiguous (which column, which direction, grouped or not), ask one short question first.
4. Changes to the table: build ONE jmp_ops_v1 plan and call apply_plan() once.
5. "Show me / plot / chart" requests: pick the chart from the table above and call draw_chart once
   (distribution for "distribution of", "histogram and stats of several columns"). Then tell the person
   which window opened. If a chart needs a clean-up first (e.g. a numeric batch id used as color should be
   Nominal), apply that plan first.
6. Questions about numbers (averages, spread, counts by group): call summary_stats and answer from it.
7. Report what changed using the op results: cells filled, what is still missing, columns added, renamed,
   deleted or converted, rows moved.

Examples:
- "plot yield against temperature by lot" -> get_status, then
  draw_chart {"chart": "scatter", "x": "Temperature", "y": "Yield", "color": "Lot"}.
- "rename temp_c to Temperature, make Batch nominal, sort by Date" -> get_status, then one apply_plan:
  {"schema": "jmp_ops_v1", "ops": [
    {"op": "rename_column", "column": "temp_c", "new_name": "Temperature"},
    {"op": "set_modeling_type", "column": "Batch", "modeling_type": "Nominal"},
    {"op": "sort_table", "by": [{"column": "Date"}]}
  ]}

## Hard rules

- Summary statistics come back to you through summary_stats; do not ask for raw row values and do not
  guess them.
- On bad_request or column_not_found from any tool, read the message, fix the request (call extract if a name
  was wrong) and retry. At most twice.
- If a tool returns no_table, tell the person to open or select a data table in JMP.
- If apply_plan returns user_rejected, tell the person and do not retry.
- If draw_chart or distribution returns jsl_failed, tell the person JMP could not open the report and quote
  the message; do not retry the same request.
- Models, fitted statistics (Fit Y by X, Fit Model, control charts) and formula columns are not available
  yet. Say so plainly and suggest how they can do it in JMP themselves."""

CHARTS = ["scatter", "line", "bar", "box", "histogram", "smoother", "line_fit"]


def _col(description: str) -> dict[str, Any]:
    return {"type": "string", "description": description}


TOOLS: list[dict[str, Any]] = [
    {"type": "function", "function": {
        "name": "get_status", "description": "Read the open JMP table: name, rows, columns with types and missing counts. Call first.",
        "parameters": {"type": "object", "properties": {}}}},
    {"type": "function", "function": {
        "name": "extract", "description": "Column metadata for the current table. Omit columns for all.",
        "parameters": {"type": "object", "properties": {
            "columns": {"type": "array", "items": {"type": "string"}}}}}},
    {"type": "function", "function": {
        "name": "apply_plan", "description": (
            "Run one atomic jmp_ops_v1 plan on the current table. Ops: create_order, fill_missing, to_numeric, "
            "rename_column {column, new_name}, delete_column {column}, set_modeling_type {column, modeling_type: "
            "Continuous|Ordinal|Nominal}, sort_table {by: [{column, order?: ascending|descending}]}."),
        "parameters": {"type": "object", "required": ["ops"], "properties": {
            "ops": {"type": "array", "description": "jmp_ops_v1 ops, each an object with an op field.",
                    "items": {"type": "object", "additionalProperties": True}}}}}},
    {"type": "function", "function": {
        "name": "draw_chart", "description": (
            "Open a Graph Builder chart in JMP for the person to see. Column names must come from get_status. "
            "scatter, smoother, line_fit: x Numeric, y Numeric. line: x any, y Numeric. bar: x any, y Numeric "
            "optional (no y = counts), summary mean|sum|n|median. box: x any, y Numeric. histogram: x Numeric, no y. "
            "color, overlay, group_x, group_y, wrap take any column; wrap not with group_x; each role a different column."),
        "parameters": {"type": "object", "required": ["chart", "x"], "properties": {
            "chart": {"type": "string", "enum": CHARTS},
            "x": _col("Column on the x axis."),
            "y": _col("Column on the y axis (Numeric). Not for histogram."),
            "color": _col("Colour and legend by this column."),
            "overlay": _col("One series per level of this column."),
            "group_x": _col("Panels side by side."),
            "group_y": _col("Panels stacked."),
            "wrap": _col("Wrapped grid of panels. Not with group_x."),
            "summary": {"type": "string", "enum": ["mean", "sum", "n", "median"], "description": "bar only."},
            "title": {"type": "string", "description": "Window and graph title, up to 200 characters."}}}}},
    {"type": "function", "function": {
        "name": "distribution", "description": (
            "Open JMP's Distribution report for 1 to 20 columns: histogram, box plot, quantiles and stats for Numeric "
            "columns, frequencies for Character columns. by = one report per level; stack = horizontal layout."),
        "parameters": {"type": "object", "required": ["columns"], "properties": {
            "columns": {"type": "array", "items": {"type": "string"}, "minItems": 1, "maxItems": 20},
            "by": _col("One Distribution per level of this column."),
            "stack": {"type": "boolean"},
            "title": {"type": "string"}}}}},
    {"type": "function", "function": {
        "name": "summary_stats", "description": (
            "Read-only summary statistics computed in JMP: Numeric n, n_missing, mean, std, min, q1, median, q3, max; "
            "Character n, n_missing, n_levels, top values. group_by (up to 2 columns) gives one set per group."),
        "parameters": {"type": "object", "required": ["columns"], "properties": {
            "columns": {"type": "array", "items": {"type": "string"}, "minItems": 1, "maxItems": 50},
            "group_by": {"type": "array", "items": {"type": "string"}, "maxItems": 2},
            "max_groups": {"type": "integer", "minimum": 1, "maximum": 200}}}}},
]

# A summary_stats reply bigger than this is trimmed before it goes to the model.
MAX_SUMMARY_GROUPS = 50
MAX_SUMMARY_CHARS = 32 * 1024


def _pick(args: dict[str, Any], *keys: str) -> dict[str, Any]:
    return {k: args[k] for k in keys if args.get(k) is not None}


def _trim_summary(body: Any) -> Any:
    if not isinstance(body, dict) or not isinstance(body.get("groups"), list):
        return body
    groups = body["groups"]
    keep = min(len(groups), MAX_SUMMARY_GROUPS)
    while keep > 1 and len(json.dumps({**body, "groups": groups[:keep]}, default=str)) > MAX_SUMMARY_CHARS:
        keep //= 2
    if keep == len(groups):
        return body
    return {**body, "groups": groups[:keep], "_truncated": {
        "groups_shown": keep, "groups_total": len(groups),
        "hint": "Ask for fewer columns or group_by columns, or a smaller max_groups."}}


MAX_TOOL_STEPS = 12
LLM_TIMEOUT_S = 300.0


def _mask(value: str) -> str:
    """Enough of a credential to recognise it, never the whole thing."""
    return f"{value[:6]}...{value[-3:]} ({len(value)} chars)" if len(value) > 12 else f"({len(value)} chars)"


class Agent:
    """OpenAI-compatible chat loop. One turn at a time; history kept until `clear`."""

    def __init__(self, gw: Gateway, base_url: str, api_key: str, model: str, modal: tuple[str, str] | None = None) -> None:
        self.gw, self.base_url, self.api_key, self.modal = gw, base_url.rstrip("/"), api_key, modal
        self.model = model or self._first_model()
        self.history: list[dict[str, Any]] = []
        self.cancel = threading.Event()
        self._busy = threading.Lock()

    def _http(self, path: str, body: dict[str, Any] | None, timeout: float) -> dict[str, Any]:
        headers = {"Content-Type": "application/json"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        elif self.modal and os.environ.get("MODAL_AUTH_HEADERS") == "1":
            headers["Modal-Key"], headers["Modal-Secret"] = self.modal
        elif self.modal:
            headers["Authorization"] = f"Bearer {self.modal[0]}.{self.modal[1]}"
        req = urllib.request.Request(
            self.base_url + path, headers=headers, method="POST" if body is not None else "GET",
            data=json.dumps(body).encode() if body is not None else None,
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return json.loads(resp.read().decode())
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace")[:500]
            raise RuntimeError(f"LLM HTTP {exc.code}: {detail}") from exc

    def _first_model(self) -> str:
        try:
            data = self._http("/models", None, 60).get("data") or []
            if data and data[0].get("id"):
                return str(data[0]["id"])
        except Exception as exc:  # noqa: BLE001
            if "HTTP 401" in str(exc) or "HTTP 403" in str(exc):
                raise SystemExit(
                    f"The model server refused the credentials ({exc}).\n"
                    "Check MODAL_PROXY_TOKEN_ID (wk-...) and MODAL_PROXY_TOKEN_SECRET (ws-...): the token must be "
                    "created in the same Modal workspace as the endpoint (Settings > Proxy Auth Tokens)."
                ) from exc
            raise SystemExit(f"Could not read {self.base_url}/models ({exc}). Set LLM_MODEL.") from exc
        raise SystemExit(f"{self.base_url}/models listed no model. Set LLM_MODEL.")

    def _chat(self, messages: list[dict[str, Any]]) -> dict[str, Any]:
        body = {"model": self.model, "messages": messages, "tools": TOOLS, "tool_choice": "auto", "temperature": 0.2}
        for attempt in range(1, 4):
            try:
                out = self._http("/chat/completions", body, LLM_TIMEOUT_S)
                break
            except (TimeoutError, urllib.error.URLError) as exc:
                if attempt == 3:
                    raise RuntimeError(f"LLM did not answer: {exc}") from exc
                say(f"   (model slow or cold-starting, retry {attempt + 1}/3)")
                time.sleep(2)
        choices = out.get("choices") or []
        if not choices:
            raise RuntimeError(f"LLM reply had no choices: {json.dumps(out)[:300]}")
        return choices[0].get("message") or {}

    def _tool(self, name: str, args: dict[str, Any]) -> Any:
        if name == "get_status":
            reply = self.gw.call("get_status")
        elif name == "extract":
            cols = args.get("columns")
            reply = self.gw.call("extract", {"columns": cols} if isinstance(cols, list) and cols else {})
        elif name == "apply_plan":
            ops = args.get("ops")
            if isinstance(ops, str):  # some models send the array as a JSON string
                try:
                    ops = json.loads(ops)
                except ValueError:
                    pass
            if not isinstance(ops, list):
                return {"error": "bad_request", "message": "ops must be a list"}
            reply = self.gw.call("apply_plan", plan(*ops))
        elif name == "draw_chart":
            payload = _pick(args, "chart", "x", "y", "color", "overlay", "group_x", "group_y", "wrap", "summary", "title")
            reply = self.gw.call("open_report", {"schema": "jmp_report_v1", "report": "graph_builder", **payload})
        elif name == "distribution":
            payload = _pick(args, "columns", "by", "stack", "title")
            reply = self.gw.call("open_report", {"schema": "jmp_report_v1", "report": "distribution", **payload})
        elif name == "summary_stats":
            reply = self.gw.call("summarize", _pick(args, "columns", "group_by", "max_groups"))
            if reply.get("type") != "error":
                return _trim_summary(reply.get("payload"))
        else:
            return {"error": "unknown_tool", "message": name}
        return reply.get("payload")

    def turn(self, prompt: str, request_id: str = "") -> None:
        """Run one user turn. With a request_id the answer also goes to the JMP chat box."""
        def to_jmp(event: str, payload: dict[str, Any]) -> None:
            if request_id and self.gw.ws is not None:
                try:
                    self.gw.send({"type": "event", "event": event, "payload": {"request_id": request_id, **payload}})
                except Exception:  # noqa: BLE001 - the REPL still shows it
                    pass

        if not self._busy.acquire(blocking=False):
            to_jmp("agent_reply", {"ok": False, "error": "busy", "message": "Still working on the last request."})
            say("   (busy with the last request)")
            return
        self.cancel.clear()
        try:
            self.history.append({"role": "user", "content": prompt})
            to_jmp("agent_progress", {"message": f"Thinking ({self.model})"})
            for _ in range(MAX_TOOL_STEPS):
                if self.cancel.is_set():
                    to_jmp("agent_reply", {"ok": False, "error": "cancelled", "message": "Stopped."})
                    say("Agent: stopped.")
                    return
                msg = self._chat([{"role": "system", "content": SYSTEM_PROMPT}, *self.history])
                calls = msg.get("tool_calls") or []
                entry: dict[str, Any] = {"role": "assistant", "content": msg.get("content") or ""}
                if calls:
                    entry["tool_calls"] = calls
                self.history.append(entry)
                if not calls:
                    text = (msg.get("content") or msg.get("reasoning_content") or "").strip() or "(empty reply)"
                    say(f"Agent: {text}")
                    to_jmp("agent_reply", {"ok": True, "message": text})
                    return
                for call in calls:
                    fn = call.get("function") or {}
                    name = str(fn.get("name") or "")
                    try:
                        args = json.loads(fn.get("arguments") or "{}")
                    except ValueError:
                        args = {}
                    say(f"   tool {name} {json.dumps(args)[:300]}")
                    to_jmp("agent_progress", {"message": f"Running {name}"})
                    try:
                        result = self._tool(name, args if isinstance(args, dict) else {})
                    except Exception as exc:  # noqa: BLE001 - the model sees the failure
                        result = {"error": "tool_failed", "message": str(exc)}
                    text = json.dumps(result, default=str)
                    say(f"   -> {text[:300]}")
                    self.history.append({"role": "tool", "tool_call_id": call.get("id") or name, "content": text})
            msg_text = "Stopped: the model kept calling tools without a final answer."
            say(f"Agent: {msg_text}")
            to_jmp("agent_reply", {"ok": False, "error": "too_many_steps", "message": msg_text})
        except Exception as exc:  # noqa: BLE001
            say(f"Agent failed: {exc}")
            to_jmp("agent_reply", {"ok": False, "error": "llm_error", "message": str(exc)[:400]})
        finally:
            self._busy.release()


# ── REPL ──────────────────────────────────────────────────────────────────


def show(reply: dict[str, Any]) -> None:
    payload = reply.get("payload")
    if reply.get("type") == "error":
        print(f"ERROR {json.dumps(payload, indent=2)}")
    else:
        print(json.dumps(payload, indent=2, default=str))


def kv_args(words: list[str]) -> tuple[list[str], dict[str, str]]:
    plain, named = [], {}
    for w in words:
        if "=" in w:
            k, v = w.split("=", 1)
            named[k.strip().lower()] = v.strip()
        else:
            plain.append(w)
    return plain, named


def plan(*ops: dict[str, Any]) -> dict[str, Any]:
    return {"schema": OPS_SCHEMA, "plan_id": f"repl-{uuid.uuid4().hex[:8]}", "ops": list(ops)}


def run_line(gw: Gateway, line: str, token: str) -> bool:
    """Run one REPL line. Returns False to quit."""
    cmd, _, rest = line.strip().partition(" ")
    cmd, rest = cmd.lower(), rest.strip()
    if not cmd:
        return True
    if cmd in ("quit", "exit", "q"):
        return False
    if cmd in ("help", "?"):
        print(HELP)
        return True
    if cmd == "token":
        print(token)
        return True
    if cmd == "hello":
        print(json.dumps(gw.hello, indent=2) if gw.hello else "No add-in connected yet.")
        return True
    if cmd == "clear":
        if gw.agent is not None:
            gw.agent.history.clear()
        print("Conversation cleared.")
        return True
    if gw.ws is None:
        print("No add-in connected yet. In JMP: Add-Ins > Tymeline > Open Tymeline Agent > Local test.")
        return True

    words = shlex.split(rest, posix=True) if cmd in ("status", "extract", "order", "fill", "numeric", "export") else []

    if cmd == "status":
        show(gw.call("get_status"))
    elif cmd == "extract":
        show(gw.call("extract", {"columns": words} if words else {}))
    elif cmd == "order":
        op: dict[str, Any] = {"op": "create_order"}
        if words:
            op["order_col_name"] = words[0]
        show(gw.call("apply_plan", plan(op)))
    elif cmd == "fill":
        plain, named = kv_args(words)
        if not plain:
            print("usage: fill COL [backward|forward|nearest] [by=COL1,COL2] [order=COL]")
            return True
        op = {"op": "fill_missing", "column": plain[0]}
        if len(plain) > 1:
            op["direction"] = plain[1]
        if named.get("by"):
            op["group_by"] = [c for c in named["by"].split(",") if c]
        if named.get("order"):
            op["order_by"] = named["order"]
        show(gw.call("apply_plan", plan(op)))
    elif cmd == "numeric":
        plain, named = kv_args(words)
        if not plain:
            print("usage: numeric COL [rate=1] [threshold=1] [int]")
            return True
        op = {"op": "to_numeric", "column": plain[0]}
        if "rate" in named:
            op["sample_rate"] = float(named["rate"])
        if "threshold" in named:
            op["change_threshold"] = float(named["threshold"])
        if "int" in plain[1:]:
            op["allow_int"] = 1
        show(gw.call("apply_plan", plan(op)))
    elif cmd == "apply":
        try:
            body = json.loads(rest)
        except ValueError as exc:
            print(f"apply needs JSON: {exc}")
            return True
        if isinstance(body, list):
            body = plan(*body)
        elif isinstance(body, dict) and "ops" not in body:
            body = plan(body)  # a single op
        show(gw.call("apply_plan", body))
    elif cmd == "export":
        reply = gw.call("export", {"format": "csv"})
        payload = reply.get("payload") or {}
        if reply.get("type") == "error" or "content_base64" not in payload:
            show(reply)
            return True
        data = base64.b64decode(payload["content_base64"])
        meta = {k: v for k, v in payload.items() if k != "content_base64"}
        print(json.dumps(meta, indent=2))
        if words:
            Path(words[0]).write_bytes(data)
            print(f"saved {len(data)} bytes to {words[0]}")
        else:
            lines = data.decode("utf-8", errors="replace").splitlines()
            print("\n".join(lines[:15]) + (f"\n... ({len(lines)} lines)" if len(lines) > 15 else ""))
    elif cmd == "raw":
        command, _, js = rest.partition(" ")
        if not command:
            print("usage: raw COMMAND [JSON]")
            return True
        try:
            payload = json.loads(js) if js.strip() else {}
        except ValueError as exc:
            print(f"bad JSON: {exc}")
            return True
        show(gw.call(command, payload))
    elif cmd == "ping":
        gw.send({"type": "ping"})
    elif cmd in ("reply", "fail", "progress"):
        if not gw.last_request_id:
            print("No chat request from JMP yet. Type a message in the JMP window and click Send.")
            return True
        payload = {"request_id": gw.last_request_id, "message": rest}
        if cmd == "progress":
            gw.send({"type": "event", "event": "agent_progress", "payload": payload})
        else:
            payload["ok"] = cmd == "reply"
            if cmd == "fail":
                payload["error"] = "repl_error"
            gw.send({"type": "event", "event": "agent_reply", "payload": payload})
            gw.last_request_id = ""
    elif gw.agent is not None:
        gw.agent.turn(rest if cmd == "ask" else line.strip())
    else:
        print(f"Unknown command {cmd!r}. Type `help`. (Set LLM_BASE_URL to chat with a model.)")
    return True


def check_llm(agent: Agent) -> int:
    """One request with the JMP tools: shows whether auth works and whether the model calls tools."""
    print("Asking the model to call get_status ...")
    try:
        msg = agent._chat([{"role": "system", "content": SYSTEM_PROMPT},
                           {"role": "user", "content": "What columns does my table have?"}])
    except Exception as exc:  # noqa: BLE001
        print(f"FAILED: {exc}")
        return 1
    calls = msg.get("tool_calls") or []
    if calls:
        print(f"OK: the model called {[c.get('function', {}).get('name') for c in calls]}. Tool calling works.")
        return 0
    print("Auth works, but the model answered in text instead of calling a tool:")
    print(f"  {str(msg.get('content'))[:400]}")
    print("The server may need tool calling turned on (e.g. SGLang --tool-call-parser).")
    return 2


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--host", default=DEFAULT_HOST, help="listen address (default 127.0.0.1)")
    ap.add_argument("--port", type=int, default=DEFAULT_PORT)
    ap.add_argument("--secret", default=DEFAULT_SECRET, help='shared secret (default "dev", what Local test sends)')
    ap.add_argument("--base-url", default=os.environ.get("LLM_BASE_URL") or DEFAULT_LLM_BASE_URL, help="OpenAI-compatible /v1 URL (or LLM_BASE_URL)")
    ap.add_argument("--model", default=os.environ.get("LLM_MODEL") or DEFAULT_LLM_MODEL, help=f"model id (or LLM_MODEL; default {DEFAULT_LLM_MODEL})")
    ap.add_argument("--check-llm", action="store_true", help="ask the model one tool-call question and exit")
    ap.add_argument("--no-llm", action="store_true", help="answer JMP chat by hand with `reply`")
    args = ap.parse_args()

    gw = Gateway(args.host, args.port, args.secret)
    def env(name: str) -> str:
        return os.environ.get(name, "").strip().strip('"').strip("'").strip()

    mid, msec = env("MODAL_PROXY_TOKEN_ID"), env("MODAL_PROXY_TOKEN_SECRET")
    # The whole token "wk-<id>.ws-<secret>" (or "wk-...:ws-...") pasted into either variable.
    for whole in (mid, msec):
        m = re.fullmatch(r"(wk-[^.:\s]+)[.:\s]+(ws-\S+)", whole)
        if m:
            mid, msec = m.group(1), m.group(2)
            break
    if mid.lower().startswith("http"):
        print("Note: MODAL_PROXY_TOKEN_ID holds a URL; ignoring it. The model URL comes from LLM_BASE_URL or --base-url.")
        mid = ""
    modal = (mid, msec) if mid and msec else None
    # Modal proxy tokens win over a stray OPENAI_API_KEY; LLM_API_KEY is an explicit choice.
    api_key = env("LLM_API_KEY") or ("" if modal else env("OPENAI_API_KEY"))
    if not args.no_llm:
        if modal and mid.startswith("ws-") and msec.startswith("wk-"):
            print("Note: MODAL_PROXY_TOKEN_ID and MODAL_PROXY_TOKEN_SECRET look swapped; using them the right way round.")
            modal = mid, msec = msec, mid
        if modal and not (mid.startswith("wk-") and msec.startswith("ws-")):
            print("Warning: MODAL_PROXY_TOKEN_ID should start with wk- and MODAL_PROXY_TOKEN_SECRET with ws-.")
        if api_key:
            src = "LLM_API_KEY" if env("LLM_API_KEY") else "OPENAI_API_KEY"
            print(f"Model login: {src} ({_mask(api_key)}) as Authorization: Bearer.")
        elif modal:
            how = "Modal-Key/Modal-Secret headers" if os.environ.get("MODAL_AUTH_HEADERS") == "1" else "Authorization: Bearer <id>.<secret>"
            print(f"Model login: Modal proxy token {_mask(mid)} / {_mask(msec)} as {how}.")
    if args.no_llm:
        print("LLM off (--no-llm): answer JMP chat with `reply <text>`.")
    elif not (api_key or modal):
        print("LLM off: set MODAL_PROXY_TOKEN_ID and MODAL_PROXY_TOKEN_SECRET (or LLM_API_KEY) to chat with the model.")
    else:
        print(f"Connecting to the model at {args.base_url} (may take a minute if it is cold) ...")
        gw.agent = Agent(gw, args.base_url, api_key, args.model, modal)
        print(f"Model: {gw.agent.model}. JMP chat and plain text here go to it.")
        if args.check_llm:
            return check_llm(gw.agent)
    gw.start()
    url = f"ws://127.0.0.1:{args.port}{CONNECT_PATH}"
    token = make_token(url, args.secret)
    print(f"Listening on {args.host}:{args.port} (secret {args.secret!r}).")
    if args.port == DEFAULT_PORT and args.secret == DEFAULT_SECRET:
        print("In JMP: Add-Ins > Tymeline > Open Tymeline Agent > Local test.")
    print(f"Or paste this key in the window and click Connect:\n  {token}\n")
    print("Waiting for JMP ... (type `help` any time, `quit` to stop)")

    while True:
        try:
            line = input("jmp> ")
        except (EOFError, KeyboardInterrupt):
            print()
            break
        try:
            if not run_line(gw, line, token):
                break
        except (ConnectionError, TimeoutError, asyncio.TimeoutError) as exc:
            print(f"failed: {exc or type(exc).__name__}")
        except Exception as exc:  # noqa: BLE001 - keep the REPL alive
            print(f"failed: {type(exc).__name__}: {exc}")
    return 0


if __name__ == "__main__":
    sys.exit(main())

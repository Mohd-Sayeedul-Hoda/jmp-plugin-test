#!/usr/bin/env python3
"""Local test gateway with a REPL for the JMP add-in. No LLM, no Go backend.

JMP dials out and this script listens, the same way as the AutoCAD and FreeCAD
gateway scripts. Once the add-in connects, you type commands here and they go
straight to JMP over agent_ws_v1 (get_status / extract / apply_plan / export).

Run it on the same PC as JMP. The add-in only trusts loopback or *.tymeline.app,
so 127.0.0.1 is the simple path (no port forwarding):

    pip install websockets
    python scripts/ws_repl.py              # listens on 127.0.0.1:9800, secret "dev"

In JMP: open a data table, then Add-Ins > Tymeline > Open Tymeline Agent > Local test.
"Local test" points at ws://127.0.0.1:9800/... with secret "dev", which is this
script's default. For another port or secret, paste the TYM1 key this script
prints and click Connect.

Anything typed into the JMP window's chat box shows up here as an agent_request.
Answer it with `reply <text>` (you play the agent).

Type `help` at the prompt for the command list.
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import json
import shlex
import sys
import threading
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
  raw COMMAND [JSON]                  send any command with any payload (to test errors)
  ping                                app-level ping; the add-in should answer pong
Chat (you are the agent for the JMP window's chat box):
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
            async with serve(self._handler, self.host, self.port, max_size=MAX_MESSAGE_BYTES, ping_interval=20, ping_timeout=20):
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
            say(f"JMP chat says: {payload.get('prompt')!r}\n  (answer with `reply <text>`; request {self.last_request_id[:8]})")
            return
        if kind == "event" and event == "agent_cancel":
            say(f"JMP pressed Stop (request {str(payload.get('request_id'))[:8]}).")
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
    if gw.ws is None:
        print("No add-in connected yet. In JMP: Add-Ins > Tymeline > Open Tymeline Agent > Local test.")
        return True

    words = shlex.split(rest, posix=True) if cmd not in ("apply", "raw", "reply", "fail", "progress") else []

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
    else:
        print(f"Unknown command {cmd!r}. Type `help`.")
    return True


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--host", default=DEFAULT_HOST, help="listen address (default 127.0.0.1)")
    ap.add_argument("--port", type=int, default=DEFAULT_PORT)
    ap.add_argument("--secret", default=DEFAULT_SECRET, help='shared secret (default "dev", what Local test sends)')
    args = ap.parse_args()

    gw = Gateway(args.host, args.port, args.secret)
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

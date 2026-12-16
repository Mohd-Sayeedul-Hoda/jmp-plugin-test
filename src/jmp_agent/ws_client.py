"""Outbound agent_ws_v1 client for the Tymeline desktop plugin hub.

Uses websockets' synchronous client in one background thread: JMP's embedded Python
has no running asyncio loop to share, and commands are handled one at a time anyway
(a JMP session does one thing at a time).

Connection rules, shared with the AutoCAD and KiCad plugins:
  - the secret goes only to a trusted gateway (wss://*.tymeline.app or loopback);
  - Authorization: Bearer <secret> and X-Tymeline-Token-Id: <token_id> on the upgrade;
  - hello is the first frame; app-level {"type":"ping"} is answered with pong;
  - a dropped socket reconnects with backoff; HTTP 401 stops for good (revoked token).

Agent chat: ask() sends agent_request; agent_progress and agent_reply events from the
backend go to on_event. Commands the agent sends back are served as above.
"""

from __future__ import annotations

import json
import logging
import threading
import uuid
from typing import Any, Callable

from websockets.exceptions import ConnectionClosed, InvalidStatus
from websockets.sync.client import ClientConnection, connect

from jmp_agent import backoff
from jmp_agent.pairing import UNAUTHORIZED_MESSAGE, UNTRUSTED_GATEWAY_MESSAGE, PairingToken, is_trusted_gateway
from jmp_agent.protocol import (
    CAD_KIND,
    COMMANDS,
    ERROR,
    EVENT,
    EVENT_AGENT_CANCEL,
    EVENT_AGENT_PROGRESS,
    EVENT_AGENT_REPLY,
    EVENT_AGENT_REQUEST,
    EVENT_HELLO,
    INTERNAL,
    MAX_INBOUND_MESSAGE_BYTES,
    NOT_SUPPORTED,
    PING,
    PONG,
    PROTOCOL_VERSION,
    RESPONSE,
    SUPPORTED_SCHEMAS,
    TOKEN_ID_HEADER,
    AgentError,
)
from jmp_agent.service import CommandService
from jmp_agent.version import PLUGIN_VERSION

_LOG = logging.getLogger("jmp_agent.ws")

# State names reported by WsClient.state.
IDLE, CONNECTING, CONNECTED, STOPPED_UNAUTHORIZED, STOPPED_UNTRUSTED, STOPPED = (
    "idle", "connecting", "connected", "unauthorized", "untrusted_gateway", "stopped",
)


class WsClient:
    def __init__(
        self,
        token: PairingToken,
        service: CommandService,
        device_id: str,
        url: str | None = None,
        notify: Callable[[str], None] | None = None,
        delay: Callable[[int], float] = backoff.delay_seconds,
        document: Callable[[], str] | None = None,
        on_event: Callable[[str, dict[str, Any]], None] | None = None,
        host_version: Callable[[], str] | None = None,
    ) -> None:
        self._token = token
        self._url = url or token.url
        self._service = service
        self._device_id = device_id
        self._notify = notify or (lambda msg: _LOG.info(msg))
        self._delay = delay
        self._document = document or (lambda: "")
        self._on_event = on_event or (lambda event, payload: None)
        self._host_version = host_version
        self._send_lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._ws: ClientConnection | None = None
        self._lock = threading.Lock()
        self._state = IDLE
        self._failed = 0
        self.connections = 0  # successful handshakes, for status and tests

    @property
    def state(self) -> str:
        with self._lock:
            return self._state

    @property
    def failed(self) -> int:
        """Failed attempts since the last successful handshake (0 while healthy)."""
        return self._failed

    def is_connected(self) -> bool:
        return self.state == CONNECTED

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self.run_forever, name="jmp-agent-ws", daemon=True)
        self._thread.start()

    def stop(self, timeout: float = 5) -> None:
        self._stop.set()
        ws = self._ws
        if ws is not None:
            try:
                ws.close()
            except Exception:  # noqa: BLE001 - closing a dead socket is fine
                pass
        if self._thread and self._thread is not threading.current_thread():
            self._thread.join(timeout)

    def ask(self, prompt: str, confirmation_required: bool = False) -> str:
        """Start an agent turn. Returns its request_id; replies arrive through on_event."""
        text = (prompt or "").strip()
        if not text:
            raise ValueError("prompt is empty")
        ws = self._ws
        if ws is None or self.state != CONNECTED:
            raise RuntimeError("not connected")
        request_id = uuid.uuid4().hex
        self._send(ws, {"type": EVENT, "event": EVENT_AGENT_REQUEST, "payload": {
            "request_id": request_id, "prompt": text, "confirmation_required": confirmation_required,
        }})
        return request_id

    def cancel(self, request_id: str) -> None:
        ws = self._ws
        if ws is None or not request_id:
            return
        self._send(ws, {"type": EVENT, "event": EVENT_AGENT_CANCEL, "payload": {"request_id": request_id}})

    def drop(self) -> None:
        """Close the current socket but keep running (tests, 'reconnect' button)."""
        ws = self._ws
        if ws is not None:
            ws.close()

    def run_forever(self) -> str:
        """Connect and serve until stop() or a permanent failure. Returns the final state."""
        if not is_trusted_gateway(self._url):
            self._set(STOPPED_UNTRUSTED)
            self._notify(UNTRUSTED_GATEWAY_MESSAGE)
            return STOPPED_UNTRUSTED
        if self._url.lower().startswith("ws://"):
            self._notify("Warning: plain ws:// gateway. Use wss:// for anything but local testing.")

        while not self._stop.is_set():
            self._set(CONNECTING)
            try:
                self._serve_one()
            except InvalidStatus as exc:
                if exc.response.status_code in (401, 403):
                    self._set(STOPPED_UNAUTHORIZED)
                    self._notify(UNAUTHORIZED_MESSAGE)
                    return STOPPED_UNAUTHORIZED
                self._failed += 1
                self._notify(f"Tymeline refused the connection (HTTP {exc.response.status_code}); retrying.")
            except (OSError, ConnectionClosed, TimeoutError) as exc:
                if self._stop.is_set():
                    break
                self._failed += 1
                if self._failed <= 3:
                    self._notify(f"Tymeline connection lost or failed: {exc}; retrying.")
            finally:
                self._ws = None
            if self._stop.is_set():
                break
            self._stop.wait(self._delay(self._failed))
        self._set(STOPPED)
        return STOPPED

    # ── one connection ────────────────────────────────────────────────────

    def _serve_one(self) -> None:
        headers = {"Authorization": f"Bearer {self._token.secret}", TOKEN_ID_HEADER: self._token.token_id}
        with connect(
            self._url,
            additional_headers=headers,
            max_size=MAX_INBOUND_MESSAGE_BYTES,
            open_timeout=15,
            user_agent_header=f"tymeline-jmp-agent/{PLUGIN_VERSION}",
        ) as ws:
            self._ws = ws
            self._send(ws, {"type": EVENT, "event": EVENT_HELLO, "payload": self._hello()})
            self._failed = 0
            self.connections += 1
            self._set(CONNECTED)
            self._notify(f"Connected to Tymeline ({self._token.safe()}).")
            while not self._stop.is_set():
                try:
                    raw = ws.recv(timeout=1)
                except TimeoutError:
                    continue
                reply = self.handle_frame(raw)
                if reply is not None:
                    self._send(ws, reply)

    def _hello(self) -> dict[str, Any]:
        hello: dict[str, Any] = {
            "protocol_version": PROTOCOL_VERSION,
            "device_id": self._device_id,
            "cad_kind": CAD_KIND,
            "plugin_version": PLUGIN_VERSION,
            "document": self._document(),
            "supported_schemas": list(SUPPORTED_SCHEMAS),
            "confirmation_required": False,
        }
        if self._host_version is not None:
            try:
                hello["jmp_version"] = self._host_version()
            except Exception:  # noqa: BLE001 - a version is nice to have, never required
                pass
        return hello

    def handle_frame(self, raw: str | bytes) -> dict[str, Any] | None:
        """Decode one inbound frame and return the reply frame, if any."""
        try:
            frame = json.loads(raw)
        except (ValueError, TypeError):
            return None
        if not isinstance(frame, dict):
            return None
        kind = frame.get("type")
        if kind == PING:
            return {"type": PONG}
        if kind == EVENT:
            event, payload = frame.get("event"), frame.get("payload")
            if event in (EVENT_AGENT_PROGRESS, EVENT_AGENT_REPLY) and isinstance(payload, dict):
                try:
                    self._on_event(event, payload)
                except Exception:  # noqa: BLE001 - a UI callback must not kill the socket
                    _LOG.exception("on_event failed for %s", event)
            return None
        if kind in (PONG, RESPONSE, ERROR) or not isinstance(kind, str):
            return None
        frame_id = frame.get("id", "")
        try:
            if kind not in COMMANDS:
                raise AgentError(NOT_SUPPORTED, f"the JMP add-in does not support {kind}")
            payload = self._service.handle(kind, frame.get("payload"))
            return {"id": frame_id, "type": RESPONSE, "payload": payload}
        except AgentError as exc:
            return {"id": frame_id, "type": ERROR, "payload": exc.payload()}
        except Exception as exc:  # noqa: BLE001 - never let one command kill the socket
            _LOG.exception("command %s failed", kind)
            return {"id": frame_id, "type": ERROR, "payload": {"error": INTERNAL, "message": str(exc)[:500]}}

    def _send(self, ws: ClientConnection, frame: dict[str, Any]) -> None:
        # ask() runs on the caller's thread, replies on the socket thread.
        with self._send_lock:
            ws.send(json.dumps(frame, separators=(",", ":")))

    def _set(self, state: str) -> None:
        with self._lock:
            self._state = state

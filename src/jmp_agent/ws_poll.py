"""agent_ws_v1 client driven by poll() on JMP's main thread: no threads at all.

JMP's embedded Python keeps the interpreter lock between Python Submit calls, so a
background socket thread barely runs: it opens the TCP connection, stalls, and times
out before sending the WebSocket handshake. This client does the same work as
WsClient, but in small non-blocking steps that the window's timer runs through
jmp_entry.pump(). Agent commands (get_status / extract / apply_plan) are therefore
served on JMP's main thread too.

It uses websockets' sans-I/O ClientProtocol (pure Python) on a non-blocking socket,
with TLS for wss://. Frame handling, hello, ask() and cancel() come from WsClient.
"""

from __future__ import annotations

import errno
import json
import os
import select
import socket
import ssl
import time
from typing import Any, Callable

from websockets.client import ClientProtocol
from websockets.exceptions import InvalidStatus
from websockets.frames import Opcode
from websockets.http11 import Response
from websockets.protocol import State
from websockets.uri import parse_uri

from jmp_agent.pairing import UNAUTHORIZED_MESSAGE, UNTRUSTED_GATEWAY_MESSAGE, is_trusted_gateway
from jmp_agent.protocol import EVENT, EVENT_HELLO, MAX_INBOUND_MESSAGE_BYTES, TOKEN_ID_HEADER
from jmp_agent.version import PLUGIN_VERSION
from jmp_agent.ws_client import (
    CONNECTED,
    CONNECTING,
    STOPPED,
    STOPPED_UNAUTHORIZED,
    STOPPED_UNTRUSTED,
    WsClient,
)

OPEN_TIMEOUT = 15.0
_IN_PROGRESS = {0, errno.EINPROGRESS, errno.EWOULDBLOCK, errno.EAGAIN, 10035}  # 10035: WSAEWOULDBLOCK
_WOULD_BLOCK = (BlockingIOError, InterruptedError, ssl.SSLWantReadError, ssl.SSLWantWriteError)


class PolledWsClient(WsClient):
    """WsClient without a thread: call poll() a few times a second."""

    def __init__(self, *args: Any, clock: Callable[[], float] = time.monotonic, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._clock = clock
        self._running = False
        self._sock: socket.socket | None = None
        self._proto: ClientProtocol | None = None
        self._uri: Any = None
        self._phase = "idle"  # idle, tcp, tls, ws, open
        self._deadline = 0.0
        self._next_try = 0.0
        self._out = bytearray()
        self._frag: tuple[Opcode, bytearray] | None = None
        self.polls = 0

    # ── lifecycle ─────────────────────────────────────────────────────────

    def start(self) -> None:
        if self._running:
            return
        if not is_trusted_gateway(self._url):
            self._set(STOPPED_UNTRUSTED)
            self._notify(UNTRUSTED_GATEWAY_MESSAGE)
            return
        if self._url.lower().startswith("ws://"):
            self._notify("Warning: plain ws:// gateway. Use wss:// for anything but local testing.")
        self._stop.clear()
        self._running = True
        self._next_try = 0.0
        self._set(CONNECTING)

    def stop(self, timeout: float = 0) -> None:
        self._stop.set()
        proto = self._proto
        if proto is not None and proto.state is State.OPEN:
            try:
                proto.send_close()
                self._flush()
            except Exception:  # noqa: BLE001 - closing a dead socket is fine
                pass
        self._close_socket()
        if self._running:
            self._running = False
            self._set(STOPPED)

    def drop(self) -> None:
        if self._sock is not None:
            self._lost(ConnectionError("dropped"))

    def run_forever(self) -> str:  # the threaded loop is not used here
        raise NotImplementedError("PolledWsClient is driven by poll()")

    # ── one step ──────────────────────────────────────────────────────────

    def poll(self) -> None:
        """Do whatever socket work is ready now, without blocking."""
        if not self._running:
            return
        self.polls += 1
        try:
            if self._sock is None:
                if self._clock() >= self._next_try:
                    self._open()
                return
            self._step()
        except InvalidStatus as exc:
            status = exc.response.status_code
            if status in (401, 403):
                self._close_socket()
                self._running = False
                self._set(STOPPED_UNAUTHORIZED)
                self._notify(UNAUTHORIZED_MESSAGE)
                return
            self._lost(exc, f"Tymeline refused the connection (HTTP {status}); retrying.")
        except Exception as exc:  # noqa: BLE001 - any socket failure means reconnect
            self._lost(exc)

    def _open(self) -> None:
        uri = parse_uri(self._url)
        family, kind, proto, _, addr = socket.getaddrinfo(uri.host, uri.port, type=socket.SOCK_STREAM)[0]
        sock = socket.socket(family, kind, proto)
        sock.setblocking(False)
        err = sock.connect_ex(addr)
        if err not in _IN_PROGRESS:
            sock.close()
            raise OSError(err, os.strerror(err))
        self._sock, self._uri, self._phase = sock, uri, "tcp"
        self._deadline = self._clock() + OPEN_TIMEOUT
        self._set(CONNECTING)

    def _step(self) -> None:
        sock = self._sock
        assert sock is not None
        if self._phase != "open" and self._clock() > self._deadline:
            raise TimeoutError(f"timed out opening the connection ({self._phase})")
        if self._phase == "tcp":
            _, writable, failed = select.select([], [sock], [sock], 0)
            if not writable and not failed:
                return
            err = sock.getsockopt(socket.SOL_SOCKET, socket.SO_ERROR)
            if err or failed:
                raise ConnectionRefusedError(err, os.strerror(err) if err else "connect failed")
            if self._uri.secure:
                ctx = ssl.create_default_context()
                self._sock = sock = ctx.wrap_socket(sock, server_hostname=self._uri.host, do_handshake_on_connect=False)
                self._phase = "tls"
            else:
                self._begin_ws()
        if self._phase == "tls":
            try:
                sock.do_handshake()  # type: ignore[attr-defined]
            except (ssl.SSLWantReadError, ssl.SSLWantWriteError):
                return
            self._begin_ws()
        self._flush()
        eof = self._read()
        self._handle_events()
        self._flush()
        proto = self._proto
        if eof or (proto is not None and proto.state is State.CLOSED):
            raise ConnectionError("connection closed by the server")

    def _begin_ws(self) -> None:
        proto = ClientProtocol(self._uri, max_size=MAX_INBOUND_MESSAGE_BYTES)
        request = proto.connect()
        request.headers["Authorization"] = f"Bearer {self._token.secret}"
        request.headers[TOKEN_ID_HEADER] = self._token.token_id
        request.headers["User-Agent"] = f"tymeline-jmp-agent/{PLUGIN_VERSION}"
        proto.send_request(request)
        self._proto, self._phase = proto, "ws"

    # ── bytes in and out ──────────────────────────────────────────────────

    def _flush(self) -> None:
        proto, sock = self._proto, self._sock
        if proto is None or sock is None:
            return
        for data in proto.data_to_send():
            self._out += data  # b"" means EOF; the socket is closed by _close_socket
        while self._out:
            try:
                n = sock.send(self._out)
            except _WOULD_BLOCK:
                return
            del self._out[:n]

    def _read(self) -> bool:
        """Feed available bytes to the protocol. True at end of stream."""
        proto, sock = self._proto, self._sock
        if proto is None or sock is None:
            return False
        for _ in range(64):
            try:
                data = sock.recv(65536)
            except _WOULD_BLOCK:
                return False
            if not data:
                proto.receive_eof()
                return True
            proto.receive_data(data)
        return False

    def _handle_events(self) -> None:
        proto = self._proto
        if proto is None:
            return
        for event in proto.events_received():
            if isinstance(event, Response):
                if proto.handshake_exc is not None:
                    raise proto.handshake_exc
                self._opened()
                continue
            if event.opcode in (Opcode.TEXT, Opcode.BINARY):
                if event.fin:
                    self._frame(bytes(event.data))
                else:
                    self._frag = (event.opcode, bytearray(event.data))
            elif event.opcode is Opcode.CONT and self._frag is not None:
                self._frag[1].extend(event.data)
                if event.fin:
                    data, self._frag = bytes(self._frag[1]), None
                    self._frame(data)
            # PING is answered by the protocol itself; CLOSE ends the stream.
        if proto.handshake_exc is not None and self._phase != "open":
            raise proto.handshake_exc

    def _opened(self) -> None:
        self._phase = "open"
        self._ws = self._proto  # WsClient.ask() checks _ws
        self._set(CONNECTED)
        self._send(None, {"type": EVENT, "event": EVENT_HELLO, "payload": self._hello()})
        self._failed = 0
        self.connections += 1
        self._notify(f"Connected to Tymeline ({self._token.safe()}).")

    def _frame(self, raw: bytes) -> None:
        reply = self.handle_frame(raw)
        if reply is not None:
            self._send(None, reply)

    def _send(self, ws: Any, frame: dict[str, Any]) -> None:
        proto = self._proto
        if proto is None or proto.state is not State.OPEN:
            raise RuntimeError("not connected")
        proto.send_text(json.dumps(frame, separators=(",", ":")).encode())
        self._flush()

    # ── failures ──────────────────────────────────────────────────────────

    def _lost(self, exc: BaseException, message: str | None = None) -> None:
        self._close_socket()
        if self._stop.is_set() or not self._running:
            return
        self._failed += 1
        if self._failed <= 3:
            self._notify(message or f"Tymeline connection lost or failed: {exc or type(exc).__name__}; retrying.")
        self._set(CONNECTING)
        self._next_try = self._clock() + self._delay(self._failed)

    def _close_socket(self) -> None:
        sock, self._sock = self._sock, None
        if sock is not None:
            try:
                sock.close()
            except OSError:
                pass
        self._proto = None
        self._ws = None
        self._phase = "idle"
        self._out.clear()
        self._frag = None

"""WsClient against a fake hub (websockets server on loopback).

The fake hub checks what the real one checks on the upgrade (bearer secret and
token-id header), records hello, sends a ping and commands, and can drop the socket
or refuse the token.
"""

import base64
import json
import queue
import threading
import time

import pytest
from websockets.protocol import State
from websockets.sync.server import serve
from websockets.http11 import Response
from websockets.datastructures import Headers

from jmp_agent.backend import MemoryBackend
from jmp_agent.pairing import PairingToken
from jmp_agent.service import CommandService
from jmp_agent.table import Table
from jmp_agent.ws_client import CONNECTED, STOPPED, STOPPED_UNAUTHORIZED, STOPPED_UNTRUSTED, WsClient


class FakeHub:
    def __init__(self, secret="s3cret", token_id="tok-1"):
        self.secret, self.token_id = secret, token_id
        self.refuse = False
        self.hellos = queue.Queue()
        self.conns = queue.Queue()
        self.server = serve(self._handler, "127.0.0.1", 0, process_request=self._auth)
        self.port = self.server.socket.getsockname()[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    @property
    def url(self):
        return f"ws://127.0.0.1:{self.port}/api/v1/integrations/plugin/connect"

    def _auth(self, conn, request):
        ok = (request.headers.get("Authorization") == f"Bearer {self.secret}"
              and request.headers.get("X-Tymeline-Token-Id") == self.token_id)
        if self.refuse or not ok:
            return Response(401, "Unauthorized", Headers(), b'{"error":"unauthorized"}')
        return None

    def _handler(self, ws):
        hello = json.loads(ws.recv(timeout=5))
        self.hellos.put(hello)
        self.conns.put(ws)
        # The test drives this socket and is its only reader (websockets forbids
        # two threads in recv()). The handler just holds it open until it closes.
        while ws.protocol.state is not State.CLOSED:
            time.sleep(0.02)

    def close(self):
        self.server.shutdown()


def rpc(ws, frame):
    ws.send(json.dumps(frame))
    return json.loads(ws.recv(timeout=5))


@pytest.fixture
def hub():
    h = FakeHub()
    yield h
    h.close()


def client_for(hub, url=None, secret="s3cret"):
    t = Table.from_csv_text("Lot,Temperature\nA,1\nA,\n", name="Runs", document="Runs.jmp")
    svc = CommandService(MemoryBackend(t))
    tok = PairingToken(url=url or hub.url, token_id="tok-1", secret=secret)
    c = WsClient(tok, svc, device_id="dev-1", delay=lambda n: 0.05, document=lambda: "Runs.jmp", notify=lambda m: None)
    return c


def wait(cond, what, timeout=5):
    end = time.time() + timeout
    while time.time() < end:
        if cond():
            return
        time.sleep(0.02)
    raise AssertionError(f"timed out waiting for {what}")


def test_hello_ping_and_commands(hub):
    c = client_for(hub)
    c.start()
    try:
        hello = hub.hellos.get(timeout=5)
        assert hello["type"] == "event" and hello["event"] == "hello"
        p = hello["payload"]
        assert p["protocol_version"] == "agent_ws_v1"
        assert p["cad_kind"] == "jmp" and p["device_id"] == "dev-1"
        assert p["document"] == "Runs.jmp" and p["supported_schemas"] == ["jmp_ops_v1", "jmp_report_v1"]
        ws = hub.conns.get(timeout=5)
        wait(lambda: c.state == CONNECTED, "connected")

        assert rpc(ws, {"type": "ping"}) == {"type": "pong"}

        r = rpc(ws, {"id": "1", "type": "get_status", "payload": {}})
        assert r["id"] == "1" and r["type"] == "response" and r["payload"]["table"] == "Runs"

        r = rpc(ws, {"id": "2", "type": "apply_plan", "payload": {
            "schema": "jmp_ops_v1", "ops": [{"op": "fill_missing", "column": "Temperature"}]}})
        assert r["type"] == "response" and r["payload"]["applied"] == 1

        r = rpc(ws, {"id": "3", "type": "extract", "payload": {"columns": ["Nope"]}})
        assert r == {"id": "3", "type": "error", "payload": {"error": "column_not_found", "message": "no column named Nope"}}

        r = rpc(ws, {"id": "4", "type": "open_design", "payload": {}})
        assert r["type"] == "error" and r["payload"]["error"] == "not_supported"

        r = rpc(ws, {"id": "5", "type": "export", "payload": {}})
        assert base64.b64decode(r["payload"]["content_base64"]).startswith(b"Lot,Temperature")
    finally:
        c.stop()
    assert c.state == STOPPED


def test_reconnects_after_a_drop(hub):
    c = client_for(hub)
    c.start()
    try:
        hub.hellos.get(timeout=5)
        ws = hub.conns.get(timeout=5)
        ws.close()
        hub.hellos.get(timeout=5)  # a second hello means it reconnected
        wait(lambda: c.connections >= 2, "second connection")
    finally:
        c.stop()


def test_unauthorized_stops_for_good(hub):
    hub.refuse = True
    c = client_for(hub)
    assert c.run_forever() == STOPPED_UNAUTHORIZED


def test_wrong_secret_is_unauthorized(hub):
    c = client_for(hub, secret="wrong")
    assert c.run_forever() == STOPPED_UNAUTHORIZED


def test_untrusted_gateway_never_dials():
    tok = PairingToken(url="wss://tymeline.app.evil.com/x", token_id="t", secret="s")
    c = WsClient(tok, CommandService(MemoryBackend()), device_id="d", notify=lambda m: None)
    assert c.run_forever() == STOPPED_UNTRUSTED


def test_internal_errors_do_not_kill_the_socket():
    class Boom:
        def handle(self, *_):
            raise RuntimeError("kaboom")

    tok = PairingToken(url="ws://127.0.0.1:1/x", token_id="t", secret="s")
    c = WsClient(tok, Boom(), device_id="d", notify=lambda m: None)
    r = c.handle_frame(json.dumps({"id": "9", "type": "get_status"}))
    assert r == {"id": "9", "type": "error", "payload": {"error": "internal_error", "message": "kaboom"}}
    assert c.handle_frame("not json") is None
    assert c.handle_frame(json.dumps({"type": "pong"})) is None

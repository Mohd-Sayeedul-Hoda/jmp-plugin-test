"""PolledWsClient: the thread-free client the JMP window drives through pump().

Uses the same fake hub as test_ws_client. A "timer" thread here plays JMP's
Schedule() loop and is the only thread that ever touches the client.
"""

import json
import threading
import time

import pytest

from jmp_agent.backend import MemoryBackend
from jmp_agent.pairing import PairingToken
from jmp_agent.service import CommandService
from jmp_agent.table import Table
from jmp_agent.ws_client import CONNECTED, CONNECTING, STOPPED, STOPPED_UNAUTHORIZED, STOPPED_UNTRUSTED
from jmp_agent.ws_poll import PolledWsClient
from test_ws_client import FakeHub, rpc, wait


class Recording(CommandService):
    def __init__(self, backend):
        super().__init__(backend)
        self.threads = set()

    def handle(self, kind, payload):
        self.threads.add(threading.get_ident())
        return super().handle(kind, payload)


@pytest.fixture
def hub():
    h = FakeHub()
    yield h
    h.close()


def make(hub, secret="s3cret", url=None, service=None):
    t = Table.from_csv_text("Lot,Temperature\nA,1\nA,\n", name="Runs", document="Runs.jmp")
    tok = PairingToken(url=url or hub.url, token_id="tok-1", secret=secret)
    return PolledWsClient(tok, service or Recording(MemoryBackend(t)), device_id="dev-1",
                          delay=lambda n: 0.05, document=lambda: "Runs.jmp", notify=lambda m: None)


class Timer:
    """Calls poll() every 10 ms on one thread, like the window's Schedule loop."""

    def __init__(self, client):
        self.client, self.ident = client, None
        self.running = True
        self.thread = threading.Thread(target=self._run, daemon=True)
        self.thread.start()

    def _run(self):
        self.ident = threading.get_ident()
        while self.running:
            self.client.poll()
            time.sleep(0.01)

    def stop(self):
        self.running = False
        self.thread.join(2)


def test_nothing_happens_without_poll(hub):
    c = make(hub)
    c.start()
    time.sleep(0.2)
    assert c.state == CONNECTING and hub.hellos.empty()
    c.stop()
    assert c.state == STOPPED


def test_hello_ping_commands_and_ask_on_the_polling_thread(hub):
    c = make(hub)
    c.start()
    timer = Timer(c)
    try:
        hello = hub.hellos.get(timeout=5)
        assert hello["event"] == "hello" and hello["payload"]["cad_kind"] == "jmp"
        assert hello["payload"]["document"] == "Runs.jmp"
        ws = hub.conns.get(timeout=5)
        wait(lambda: c.state == CONNECTED, "connected")

        assert rpc(ws, {"type": "ping"}) == {"type": "pong"}
        r = rpc(ws, {"id": "1", "type": "get_status", "payload": {}})
        assert r["id"] == "1" and r["payload"]["table"] == "Runs"
        r = rpc(ws, {"id": "2", "type": "apply_plan", "payload": {
            "schema": "jmp_ops_v1", "ops": [{"op": "fill_missing", "column": "Temperature"}]}})
        assert r["payload"]["applied"] == 1
        assert c._service.threads == {timer.ident}

        rid = c.ask("hello agent")
        frame = json.loads(ws.recv(timeout=5))
        assert frame["event"] == "agent_request" and frame["payload"]["request_id"] == rid
    finally:
        timer.stop()
        c.stop()
    assert c.state == STOPPED


def test_large_frame_round_trip(hub):
    c = make(hub)
    c.start()
    timer = Timer(c)
    try:
        hub.hellos.get(timeout=5)
        ws = hub.conns.get(timeout=5)
        wait(lambda: c.state == CONNECTED, "connected")
        r = rpc(ws, {"id": "x" * 300_000, "type": "get_status", "payload": {}})
        assert r["id"] == "x" * 300_000
    finally:
        timer.stop()
        c.stop()


def test_reconnects_after_a_drop(hub):
    c = make(hub)
    c.start()
    timer = Timer(c)
    try:
        hub.hellos.get(timeout=5)
        hub.conns.get(timeout=5).close()
        hub.hellos.get(timeout=5)
        wait(lambda: c.connections >= 2, "second connection")
    finally:
        timer.stop()
        c.stop()


@pytest.mark.parametrize("refuse,secret", [(True, "s3cret"), (False, "wrong")])
def test_unauthorized_stops_for_good(hub, refuse, secret):
    hub.refuse = refuse
    c = make(hub, secret=secret)
    c.start()
    end = time.time() + 5
    while c.state != STOPPED_UNAUTHORIZED and time.time() < end:
        c.poll()
        time.sleep(0.01)
    assert c.state == STOPPED_UNAUTHORIZED


def test_refused_port_retries_quietly():
    tok = PairingToken(url="ws://127.0.0.1:1/x", token_id="t", secret="s")
    msgs = []
    c = PolledWsClient(tok, CommandService(MemoryBackend()), device_id="d", delay=lambda n: 0.01, notify=msgs.append)
    c.start()
    end = time.time() + 2
    while c._failed < 2 and time.time() < end:
        c.poll()
        time.sleep(0.01)
    assert c.state == CONNECTING and c._failed >= 2
    assert any("lost or failed" in m for m in msgs)
    c.stop()


def test_untrusted_gateway_never_dials():
    tok = PairingToken(url="wss://tymeline.app.evil.com/x", token_id="t", secret="s")
    c = PolledWsClient(tok, CommandService(MemoryBackend()), device_id="d", notify=lambda m: None)
    c.start()
    c.poll()
    assert c.state == STOPPED_UNTRUSTED

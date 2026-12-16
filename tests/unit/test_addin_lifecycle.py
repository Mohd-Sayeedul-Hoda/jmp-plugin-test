"""The add-in's lifetime (jmp_entry): start, tick, pairing, disconnect, forget, shutdown.

These play addinLoad.jsl's timer by calling tick() in a loop on this thread, against
the fake hub from test_ws_client, with JMP's module replaced by FakeJmp. They do not
prove anything about real JMP: the JSL side has its own checks in test_package.py and
must be run on JMP (see the Phase 1 exit check in the plan).
"""

import json
import sys
import time

import pytest

from jmp_agent import jmp_entry, pairing
from test_jmp_host import FakeJmp, runs_table
from test_ws_client import FakeHub


@pytest.fixture
def hub():
    h = FakeHub()
    yield h
    h.close()


@pytest.fixture
def addin(monkeypatch, tmp_path):
    """A fresh add-in state with its own config folder; shut down after the test."""
    monkeypatch.setenv("JMP_AGENT_CONFIG_DIR", str(tmp_path))
    fake = FakeJmp(runs_table())
    monkeypatch.setitem(sys.modules, "jmp", fake)
    monkeypatch.setattr(jmp_entry, "_S", jmp_entry._State())
    jmp_entry.setup(str(tmp_path))
    yield fake
    jmp_entry.shutdown()


def token(hub, secret="s3cret"):
    return pairing.make_token(hub.url, secret, token_id="tok-1")


def tick_until(pred, seconds=5.0):
    """Tick like the timer until pred(last tick) is true. Returns every tick seen."""
    seen = []
    end = time.time() + seconds
    while time.time() < end:
        t = json.loads(jmp_entry.tick())
        seen.append(t)
        if pred(t):
            return seen
        time.sleep(0.01)
    raise AssertionError(f"timed out; last tick {seen[-1] if seen else None}")


def online(t):
    return t["state"] == "online"


def test_no_saved_pairing_asks_once_and_does_not_dial(hub, addin):
    assert jmp_entry.start() == "pairing_required"
    t = json.loads(jmp_entry.tick())
    assert t["state"] == "pairing_required" and t["prompt"] == 0
    assert hub.hellos.empty()


def test_new_token_is_saved_only_after_the_hub_accepts_it(hub, addin):
    assert "connecting" in jmp_entry.connect(token(hub))
    assert pairing.load_pairing() is None  # not before acceptance
    assert json.loads(jmp_entry.tick())["saved"] == 0
    seen = tick_until(online)
    assert seen[-1]["saved"] == 1
    assert [t["accepted"] for t in seen].count(True) == 1
    assert any("Paired." in n for t in seen for n in t["notices"])
    saved = pairing.load_pairing()
    assert saved is not None and saved.token_id == "tok-1"
    assert json.loads(jmp_entry.tick())["accepted"] == 0  # reported once


def test_hello_advertises_ops_and_report_schemas(hub, addin):
    jmp_entry.connect(token(hub))
    tick_until(online)
    hello = hub.hellos.get(timeout=5)["payload"]
    assert hello["supported_schemas"] == ["jmp_ops_v1", "jmp_report_v1"]
    assert hello["document"] == "Runs.jmp"


def test_saved_pairing_starts_silently_even_without_a_table(hub, addin):
    addin.table = None
    pairing.save_pairing(pairing.parse_token(token(hub)))
    assert jmp_entry.start() == "connecting"
    seen = tick_until(online)
    assert not any(t["prompt"] or t["accepted"] for t in seen)
    assert hub.hellos.get(timeout=5)["payload"]["document"] == ""


def test_setup_and_start_twice_keep_one_client(hub, addin, tmp_path):
    pairing.save_pairing(pairing.parse_token(token(hub)))
    jmp_entry.start()
    tick_until(online)
    first = jmp_entry._S.client
    jmp_entry.setup(str(tmp_path))  # a second load in the same JMP session
    assert jmp_entry.start() == "running"
    for _ in range(20):
        jmp_entry.tick()
        time.sleep(0.01)
    assert jmp_entry._S.client is first and first.connections == 1
    hub.hellos.get(timeout=5)
    assert hub.hellos.empty()


def test_malformed_or_untrusted_token_keeps_the_saved_pairing(hub, addin):
    pairing.save_pairing(pairing.parse_token(token(hub)))
    jmp_entry.start()
    tick_until(online)
    client = jmp_entry._S.client
    assert "must start with TYM1" in jmp_entry.connect("not-a-token")
    evil = pairing.make_token("wss://tymeline.app.evil.com/x", "s", token_id="t")
    assert "outside Tymeline" in jmp_entry.connect(evil)
    assert jmp_entry._S.client is client and json.loads(jmp_entry.tick())["state"] == "online"
    assert pairing.load_pairing().token_id == "tok-1"


def test_refused_token_prompts_once_keeps_old_pairing_and_stops_retrying(hub, addin):
    pairing.save_pairing(pairing.parse_token(token(hub)))
    jmp_entry.connect(token(hub, secret="wrong"))
    seen = tick_until(lambda t: t["state"] == "pairing_required")
    assert [t["prompt"] for t in seen].count(True) == 1
    assert any("pairing saved earlier is kept" in n for t in seen for n in t["notices"])
    later = [json.loads(jmp_entry.tick()) for _ in range(5)]
    assert not any(t["prompt"] for t in later)
    assert jmp_entry._S.client is None  # no retry loop with the rejected secret
    assert pairing.load_pairing().secret == "s3cret"
    assert "connecting" in jmp_entry.reconnect()
    tick_until(online)


def test_revoked_saved_pairing_prompts_once(hub, addin):
    pairing.save_pairing(pairing.parse_token(token(hub)))
    hub.refuse = True
    jmp_entry.start()
    seen = tick_until(lambda t: t["state"] == "pairing_required")
    assert [t["prompt"] for t in seen].count(True) == 1
    assert "refused" in seen[-1]["status"]


def test_disconnect_pauses_until_reconnect(hub, addin):
    jmp_entry.connect(token(hub))
    tick_until(online)
    assert "disconnected" in jmp_entry.disconnect()
    assert jmp_entry.start() == "paused"
    for _ in range(10):
        assert json.loads(jmp_entry.tick())["state"] == "disconnected"
    assert "connecting" in jmp_entry.reconnect()
    tick_until(online)


def test_forget_stops_and_removes_only_the_local_pairing(hub, addin):
    jmp_entry.connect(token(hub))
    tick_until(online)
    assert "removed" in jmp_entry.forget()
    assert pairing.load_pairing() is None and jmp_entry._S.client is None
    t = json.loads(jmp_entry.tick())
    assert t["state"] == "pairing_required" and t["saved"] == 0
    assert "no saved pairing" in jmp_entry.forget()


def test_shutdown_stops_once_and_keeps_the_pairing(hub, addin):
    jmp_entry.connect(token(hub))
    tick_until(online)
    client = jmp_entry._S.client
    jmp_entry.shutdown()
    jmp_entry.shutdown()  # unload after an earlier stop: no error
    assert client.state == "stopped" and jmp_entry._S.client is None
    assert pairing.load_pairing() is not None
    # The next load starts again with the saved pairing.
    assert jmp_entry.start() == "connecting"
    tick_until(online)


def test_gateway_outage_retries_without_blocking_the_timer(addin):
    pairing.save_pairing(pairing.parse_token(pairing.make_token("ws://127.0.0.1:1/x", "s", token_id="t")))
    jmp_entry.start()
    jmp_entry._S.client._delay = lambda n: 0.01
    slowest = 0.0
    end = time.time() + 3
    state = ""
    while time.time() < end and state != "retrying":
        t0 = time.perf_counter()
        state = json.loads(jmp_entry.tick())["state"]
        slowest = max(slowest, time.perf_counter() - t0)
        time.sleep(0.01)
    assert state == "retrying"
    assert slowest < 0.2
    assert pairing.load_pairing() is not None


def test_diagnostics_has_no_secret(hub, addin):
    jmp_entry.connect(token(hub))
    tick_until(online)
    text = jmp_entry.diagnostics()
    assert "s3cret" not in text and "Saved pairing: token_id=tok-1" in text
    assert "Timer: running" in text

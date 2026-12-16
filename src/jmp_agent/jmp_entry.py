"""What the add-in's JSL calls (addinLoad.jsl, connection.jsl, through Python Submit).

Every function here runs on JMP's main thread and returns quickly. There are no
threads: JMP keeps Python's lock between Python Submit calls, so a socket thread
would starve. The connection lives as long as the add-in, not as long as a window:
addinLoad.jsl starts one timer per load that calls tick() a few times a second;
tick() does the socket work that is ready (PolledWsClient.poll), serves the hub's
commands on this thread, saves a new pairing once the hub accepts it, and returns
the connection state for the Connection window, if it is open.

Add-in lifetime (addinLoad.jsl / addinUnload.jsl):
    setup(home)        once per load; idempotent; home is the add-in folder
    start()            once per load: connect with the saved pairing, without waiting.
                       Returns "connecting", "running", "paused" or "pairing_required"
    tick()             one timer step; JSON {state, status, notices, prompt, accepted}
    shutdown()         add-in unload or JMP exit: stop the client once, keep the pairing

Connection window (connection.jsl):
    connect(token)     check a new token locally and connect; it is saved only after
                       the hub accepts it (tick reports accepted). Empty: the saved pairing
    disconnect()       stop and stay stopped for this launch
    reconnect()        connect again with the saved pairing
    forget()           stop and delete the saved pairing (not the connection in Tymeline)
    status_text()      one line: Online, Connecting, Retrying, Disconnected, Pairing required
    diagnostics()      a short report without secrets or table contents

Development only (scripts/, tests; not in the shipping window):
    local_token(), ask(prompt), cancel(), pump(), pump_chat(), chat_json(text), diagnose()
"""

from __future__ import annotations

import json
import logging
import queue
import sys
import time
import traceback
from typing import Any

from jmp_agent import chat_render, device_id, pairing, paths
from jmp_agent.jmp_host import JmpBackend, MainThread
from jmp_agent.protocol import EVENT_AGENT_PROGRESS, EVENT_AGENT_REPLY, AgentError
from jmp_agent.service import CommandService
from jmp_agent.version import PLUGIN_VERSION
from jmp_agent.ws_client import (
    CONNECTED,
    CONNECTING,
    STOPPED,
    STOPPED_UNAUTHORIZED,
    STOPPED_UNTRUSTED,
)
from jmp_agent.ws_poll import PolledWsClient

_LOG = logging.getLogger("jmp_agent.entry")

# Without a running timer, ask() serves the agent's turn itself, up to this long.
_ASK_WAIT_SECONDS = 180.0
# The timer counts as running if it ticked this recently.
_TIMER_ALIVE_SECONDS = 2.0


class _State:
    def __init__(self) -> None:
        self.home = ""
        self.main = MainThread()
        self.backend: JmpBackend | None = None
        self.client: PolledWsClient | None = None
        self.token: pairing.PairingToken | None = None
        # (role, text): role is agent, error, system or progress (chat_render.message).
        self.lines: "queue.Queue[tuple[str, str]]" = queue.Queue()
        self.request_id = ""
        self.pumps = 0
        self.timer_pumps = 0
        self.last_timer = 0.0
        self.replied = ""
        # A token typed in the window, saved only once the hub accepts it.
        self.pending: pairing.PairingToken | None = None
        self.paused = False  # Disconnect clicked: no reconnect until Reconnect or Connect
        self.prompt = False  # tell the window to open: the hub refused the pairing
        self.accepted = False  # tell the window to close: a new token was accepted
        self.refused = ""  # the stop state of a client the hub refused, until the next connect
        self.ticks = 0
        self.saved: bool | None = None  # cached: is a pairing saved? None = read the file


_S = _State()


def setup(home: str = "") -> str:
    _S.home = home
    _log_to_file()
    if _S.backend is None:
        try:
            _S.backend = JmpBackend(_S.main)
        except RuntimeError as exc:
            return f"Tymeline: {exc}"
    saved = pairing.load_pairing()
    if saved:
        how = "encrypted for your Windows user" if pairing.pairing_encrypted() else "readable only by you"
        hint = f"Saved pairing: {saved.url} ({how})."
    else:
        hint = "Not paired yet. Paste the JMP pairing token from Tymeline."
    return f"Tymeline for JMP {PLUGIN_VERSION}. {hint}"


def local_token() -> str:
    return pairing.local_test_token()


def connect(token_text: str = "") -> str:
    """Check the token and start connecting; never waits for the network.

    A new token is not saved here: tick() saves it once the hub accepts it, so a
    mistyped or revoked token never replaces a pairing that works.
    """
    if _S.backend is None:
        return "Tymeline: the add-in is still starting. Try again in a moment."
    text = (token_text or "").strip()
    try:
        tok = pairing.parse_token(text) if text else pairing.load_pairing()
    except ValueError as exc:
        return f"Tymeline: {exc}"
    if tok is None:
        return "Tymeline: paste the pairing token from Tymeline first."
    if not pairing.is_trusted_gateway(tok.url):
        return f"Tymeline: {pairing.UNTRUSTED_GATEWAY_MESSAGE}"
    _stop_client()
    _S.paused = False
    _S.pending = tok if text else None
    _S.prompt = _S.accepted = False

    backend = _S.backend
    client_ref: list[PolledWsClient] = []
    service = CommandService(backend, connected=lambda: bool(client_ref) and client_ref[0].state == CONNECTED)

    def document() -> str:
        try:
            return _S.main.call(lambda: backend.current_table().document, timeout=3)
        except Exception:  # noqa: BLE001 - hello goes out without a document (no table open)
            return ""

    client = PolledWsClient(
        tok, service, device_id.get_or_create(),
        notify=lambda msg: _S.lines.put(("system", str(msg))),
        document=document,
        on_event=_on_event,
        host_version=backend.host_version,
    )
    client_ref.append(client)
    _S.client, _S.token = client, tok
    client.start()
    return f"Tymeline: connecting to {tok.url} ..."


def start() -> str:
    """Once per add-in load. Safe to call again: an existing client is kept."""
    if _S.backend is None:
        return "error"
    client = _S.client
    if client is not None and client.state not in (STOPPED, STOPPED_UNAUTHORIZED, STOPPED_UNTRUSTED):
        return "running"
    if _S.paused:
        return "paused"
    if pairing.load_pairing() is None:
        return "pairing_required"
    connect("")
    return "connecting"


def reconnect() -> str:
    if pairing.load_pairing() is None:
        return "Tymeline: no saved pairing. Paste a token from Tymeline and click Connect."
    return connect("")


def shutdown() -> str:
    """Add-in disabled or JMP exiting: stop once. The saved pairing stays."""
    _stop_client()
    _S.pending = None
    return ""


def auto_connect() -> str:
    """Connect with the saved pairing ('' when nothing is saved or already running)."""
    return "" if start() in ("pairing_required", "running", "paused", "error") else f"Tymeline: connecting to {_S.token.url} ..."


def forget() -> str:
    _stop_client()
    _S.pending = None
    _S.paused = False
    removed = pairing.clear_pairing()
    _S.saved = None
    return ("Tymeline: saved pairing removed from this computer. Paste a token and Connect to pair again."
            if removed else "Tymeline: no saved pairing.")


def ask(prompt: str) -> str:
    client = _S.client
    if client is None or client.state != CONNECTED:
        return "Tymeline: not connected. Click Connect first."
    try:
        _S.request_id = client.ask(prompt)
    except (ValueError, RuntimeError) as exc:
        return f"Tymeline: {exc}"
    except Exception as exc:  # noqa: BLE001
        return f"Tymeline: could not send: {exc}"
    if not timer_alive():
        _serve_turn(client, _S.request_id)
    return ""


def timer_alive() -> bool:
    return _S.last_timer > 0 and time.monotonic() - _S.last_timer < _TIMER_ALIVE_SECONDS


def _serve_turn(client: PolledWsClient, request_id: str) -> None:
    """The window's timer is not running: poll here until the agent replies.

    JMP is busy meanwhile, and the chat shows the turn when it ends.
    """
    _LOG.info("timer not running; serving the agent turn inside ask()")
    deadline = time.monotonic() + _ASK_WAIT_SECONDS
    while _S.replied != request_id and time.monotonic() < deadline:
        if client.state != CONNECTED:
            _S.lines.put(("system", "the connection dropped during the agent's turn."))
            return
        _S.main.pump()
        client.poll()
        time.sleep(0.02)
    if _S.replied != request_id:
        _S.lines.put(("system", "no reply from the agent yet. Click Send again, or check the agent."))


def cancel() -> str:
    if _S.client is not None and _S.request_id:
        try:
            _S.client.cancel(_S.request_id)
        except Exception:  # noqa: BLE001
            pass
        return "Tymeline: asked the agent to stop."
    return ""


_PREFIX = {"agent": "Agent: ", "system": "Tymeline: ", "progress": "   ... ", "error": ""}


def pump(from_timer: bool = False) -> str:
    """Run queued work; new chat lines as plain text."""
    return "\n".join(_PREFIX.get(role, "") + text for role, text in _pump(from_timer))


def pump_chat(from_timer: bool = False) -> str:
    """Run queued work; new chat messages as JSON for the window ('' if none)."""
    items = _pump(from_timer)
    return chat_render.to_json(items) if items else ""


def chat_json(text: str) -> str:
    """Lines returned by connect(), ask(), cancel(), ... as chat JSON ('' if empty)."""
    items = [chat_render.classify(line) for line in (text or "").split("\n") if line.strip()]
    return chat_render.to_json(items) if items else ""


def _pump(from_timer: bool) -> list[tuple[str, str]]:
    _S.pumps += 1
    if from_timer:
        _S.timer_pumps += 1
        _S.last_timer = time.monotonic()
    try:
        _S.main.pump()
    except Exception:  # noqa: BLE001 - a failing job reports through its own reply
        _LOG.exception("pump failed")
    client = _S.client
    if client is not None:
        try:
            client.poll()
        except Exception:  # noqa: BLE001 - poll() handles its own failures; never break the timer
            _LOG.exception("poll failed")
        _after_poll(client)
    out: list[tuple[str, str]] = []
    while True:
        try:
            out.append(_S.lines.get_nowait())
        except queue.Empty:
            break
    return out


def _after_poll(client: PolledWsClient) -> None:
    """Save a newly accepted token; ask for a new one when the hub refuses it."""
    state = client.state
    if state == CONNECTED and _S.pending is not None:
        tok, _S.pending = _S.pending, None
        _S.accepted = True
        try:
            pairing.save_pairing(tok)
            _S.saved = True
            _S.lines.put(("system", "Paired. Tymeline reconnects by itself when JMP starts."))
        except OSError as exc:
            _LOG.warning("could not save the pairing: %s", exc)
            _S.lines.put(("system", f"Connected, but the pairing could not be saved ({exc.strerror or exc}). "
                                    "Paste the token again after restarting JMP."))
    elif state in (STOPPED_UNAUTHORIZED, STOPPED_UNTRUSTED) and _S.client is client:
        # The client has stopped for good. Report it once, then drop it.
        _S.client = None
        _S.prompt = True
        if _S.pending is not None:
            _S.pending = None
            if pairing.load_pairing() is not None:
                _S.lines.put(("system", "That token was refused. The pairing saved earlier is kept: "
                                        "click Reconnect to use it, or paste another token."))
        _S.refused = state


def tick() -> str:
    """One step of the add-in's timer, as JSON for the Connection window."""
    _S.ticks += 1
    items = _pump(True)
    state, status = connection_state()
    out = {
        "state": state,
        "status": status,
        "notices": [text for role, text in items if role in ("system", "error")],
        # 1/0 rather than true/false: simpler for JSL's Parse JSON.
        "prompt": int(_S.prompt),
        "accepted": int(_S.accepted),
        "saved": int(_has_saved()),
    }
    _S.prompt = _S.accepted = False
    return json.dumps(out)


def _has_saved() -> bool:
    """Whether a pairing is saved, without reading (and decrypting) it on every tick."""
    if _S.saved is None:
        _S.saved = pairing.load_pairing() is not None
    return _S.saved


def connection_state() -> tuple[str, str]:
    """(key, label): online, connecting, retrying, disconnected or pairing_required."""
    client = _S.client
    where = _S.token.url if _S.token else ""
    if client is None:
        refused = _S.refused
        if refused == STOPPED_UNTRUSTED:
            return "pairing_required", "Pairing required: that token points outside Tymeline."
        if refused == STOPPED_UNAUTHORIZED:
            return "pairing_required", "Pairing required: Tymeline refused the token (revoked, expired or wrong)."
        if _S.paused:
            return "disconnected", "Disconnected. Click Reconnect to go online."
        if not _has_saved():
            return "pairing_required", "Pairing required: paste the JMP pairing token from Tymeline."
        return "disconnected", "Disconnected"
    state = client.state
    if state == CONNECTED:
        return "online", f"Online: {where}"
    if state == CONNECTING:
        if client.failed > 0:
            return "retrying", f"Retrying {where} (attempt {client.failed + 1}) ..."
        return "connecting", f"Connecting to {where} ..."
    if state == STOPPED_UNAUTHORIZED:
        return "pairing_required", "Pairing required: Tymeline refused the token (revoked, expired or wrong)."
    if state == STOPPED_UNTRUSTED:
        return "pairing_required", "Pairing required: that token points outside Tymeline."
    return "disconnected", "Disconnected"


def status_text() -> str:
    return connection_state()[1]


def disconnect() -> str:
    """Stop, and do not reconnect for the rest of this launch (Reconnect resumes)."""
    stopped = _stop_client()
    _S.pending = None
    _S.paused = True
    return "Tymeline: disconnected. Click Reconnect to go online again." if stopped else ""


def _stop_client() -> bool:
    client, _S.client = _S.client, None
    _S.refused = ""
    if client is None:
        return False
    try:
        client.stop(timeout=0)
    except Exception:  # noqa: BLE001 - stopping must never raise into JSL
        _LOG.exception("stop failed")
    return True


def diagnostics() -> str:
    """Short report for the Connection window: no secrets, no table contents."""
    lines = [f"Tymeline for JMP {PLUGIN_VERSION}", f"Python {sys.version.split()[0]} on {sys.platform}"]
    try:
        import websockets

        lines.append(f"websockets {getattr(websockets, '__version__', '?')}")
    except Exception as exc:  # noqa: BLE001
        lines.append(f"websockets: NOT importable ({type(exc).__name__})")
    lines.append(f"Add-in folder: {_S.home or '(not set)'}")
    lines.append(f"Config folder: {paths.config_dir()}")
    saved = pairing.load_pairing()
    if saved:
        how = "encrypted" if pairing.pairing_encrypted() else "owner-only file"
        lines.append(f"Saved pairing: token_id={saved.token_id} url={saved.url} ({how})")
    else:
        lines.append("Saved pairing: none")
    lines.append(f"Connection: {status_text()}")
    client = _S.client
    if client is not None:
        lines.append(f"Connections this launch: {client.connections}; failed attempts now: {client.failed}")
    last = _S.last_timer
    ago = f"{time.monotonic() - last:.1f}s ago" if last else "never"
    lines.append(f"Timer: {'running' if timer_alive() else 'NOT running'}; {_S.timer_pumps} ticks, last {ago}")
    return "\n".join(lines)


def diagnose() -> str:
    """A plain-text report to paste back to the developer."""
    lines = [f"Tymeline for JMP {PLUGIN_VERSION}", f"Python {sys.version.split()[0]} on {sys.platform}"]
    lines.append(f"Add-in folder: {_S.home or '(not set)'}")
    lines.append(f"Config folder: {paths.config_dir()}")
    try:
        import websockets

        lines.append(f"websockets {getattr(websockets, '__version__', '?')} from {websockets.__file__}")
    except Exception as exc:  # noqa: BLE001
        lines.append(f"websockets: NOT importable ({exc}). Fix: import jmputils; jmputils.jpip('install', 'websockets')")
    try:
        import jmp  # type: ignore[import-not-found]

        lines.append(f"jmp module: version={getattr(jmp, '__version__', '?')}")
        lines.append("jmp has: " + ", ".join(n for n in dir(jmp) if not n.startswith("_")))
        dt = jmp.current() if hasattr(jmp, "current") else None
        lines.append(f"jmp.current(): {type(dt).__name__} name={getattr(dt, 'name', '?')!r}")
        if dt is not None:
            lines.append("table has: " + ", ".join(n for n in dir(dt) if not n.startswith("_")))
            try:
                col = dt[0]
                lines.append(f"dt[0]: {type(col).__name__} name={getattr(col, 'name', '?')!r}")
                lines.append("column has: " + ", ".join(n for n in dir(col) if not n.startswith("_")))
            except Exception as exc:  # noqa: BLE001
                lines.append(f"reading dt[0] failed: {exc!r}")
    except Exception as exc:  # noqa: BLE001
        lines.append(f"jmp module: NOT importable ({exc})")
    if _S.backend is not None:
        try:
            t = _S.backend.current_table()
            snap = t.snapshot()
            lines.append(f"JSL bridge OK: table {snap['table']!r}, {snap['n_rows']} rows, {snap['n_cols']} columns")
            for c in snap["columns"][:10]:
                lines.append(f"  {c['name']}: {c['data_type']} / {c['modeling_type']}, {c['n_missing']} missing")
        except AgentError as exc:
            lines.append(f"JSL bridge: {exc.code}: {exc.message}")
        except Exception:  # noqa: BLE001
            lines.append("JSL bridge failed:\n" + traceback.format_exc(limit=3))
        try:
            lines.extend(_S.backend.diagnose_reports())
        except Exception:  # noqa: BLE001
            lines.append("reports check failed:\n" + traceback.format_exc(limit=3))
    lines.append(f"Connection: {status_text()}")
    last = _S.last_timer
    ago = f"{time.monotonic() - last:.1f}s ago" if last else "never"
    state = "running" if timer_alive() else "NOT running"
    lines.append(f"Timer: {state}; ticked {_S.timer_pumps} times, last {ago}; pump() calls in all: {_S.pumps}")
    return "\n".join(lines)


def _on_event(event: str, payload: dict[str, Any]) -> None:
    message = str(payload.get("message") or "").strip()
    if event == EVENT_AGENT_PROGRESS:
        if message:
            _S.lines.put(("progress", message))
    elif event == EVENT_AGENT_REPLY:
        _S.replied = str(payload.get("request_id") or "")
        if payload.get("ok"):
            _S.lines.put(("agent", message or "Done."))
        else:
            code = payload.get("error") or "error"
            _S.lines.put(("error", f"Agent ({code}): {message}"))


def _log_to_file() -> None:
    root = logging.getLogger("jmp_agent")
    if any(getattr(h, "_tymeline", False) for h in root.handlers):
        return
    try:
        handler = logging.FileHandler(paths.config_dir() / "jmp-agent.log", encoding="utf-8")
    except OSError:
        return
    handler._tymeline = True  # type: ignore[attr-defined]
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s %(message)s"))
    root.addHandler(handler)
    root.setLevel(logging.INFO)

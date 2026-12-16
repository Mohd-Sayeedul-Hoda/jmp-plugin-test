"""What the Tymeline window in JMP calls (tymeline.jsl, through Python Submit).

Every function here runs on JMP's main thread and returns quickly. There are no
threads: JMP keeps Python's lock between Python Submit calls, so a socket thread
would starve. The window's timer calls pump() a few times a second; pump() does the
socket work that is ready (PolledWsClient.poll), serves the agent's commands on this
thread, and hands new chat lines to the window.

    setup(home)        once per window; home is the add-in folder
    local_token()      a TYM1 token for the local test backend (127.0.0.1:9800, secret dev)
    connect(token)     pair with token (or the saved pairing when token is empty) and connect
    auto_connect()     connect with the saved pairing, if there is one (the window calls it on open)
    forget()           disconnect and delete the saved pairing
    ask(prompt)        send a chat message to the agent
    cancel()           stop the agent's current turn
    pump()             run queued JMP work; returns new chat lines ('' if none)
    pump_chat()        the same, as JSON chat messages with the agent's markdown in blocks (chat_render)
    chat_json(text)    a line from connect()/ask()/... as the same JSON, for the window
    status_text()      one line for the window's status bar
    disconnect()
    diagnose()         what this JMP offers (Python, jmp module, JSL bridge, report templates), for bug reports
"""

from __future__ import annotations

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
    STOPPED_UNAUTHORIZED,
    STOPPED_UNTRUSTED,
)
from jmp_agent.ws_poll import PolledWsClient

_LOG = logging.getLogger("jmp_agent.entry")

# connect() polls this long itself, so connecting works even if the timer does not.
_CONNECT_WAIT_SECONDS = 2.0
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
        hint = "Not paired yet. Click Local test, or paste a token from Tymeline."
    return f"Tymeline for JMP {PLUGIN_VERSION}. {hint}"


def local_token() -> str:
    return pairing.local_test_token()


def connect(token_text: str = "") -> str:
    if _S.backend is None:
        return "Tymeline: run setup first (reopen the Tymeline window)."
    text = (token_text or "").strip()
    try:
        tok = pairing.parse_token(text) if text else pairing.load_pairing()
    except ValueError as exc:
        return f"Tymeline: {exc}"
    if tok is None:
        return "Tymeline: paste a token first, or click Local test."
    if not pairing.is_trusted_gateway(tok.url):
        return f"Tymeline: {pairing.UNTRUSTED_GATEWAY_MESSAGE}"
    if text:
        pairing.save_pairing(tok)
    disconnect()

    backend = _S.backend
    client_ref: list[PolledWsClient] = []
    service = CommandService(backend, connected=lambda: bool(client_ref) and client_ref[0].state == CONNECTED)

    def document() -> str:
        try:
            return _S.main.call(lambda: backend.current_table().document, timeout=3)
        except Exception:  # noqa: BLE001 - hello goes out without a document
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
    deadline = time.monotonic() + _CONNECT_WAIT_SECONDS
    while client.state == CONNECTING and client.connections == 0 and time.monotonic() < deadline:
        _S.main.pump()
        client.poll()
        time.sleep(0.02)
    return f"Tymeline: connecting to {tok.url} ..."


def auto_connect() -> str:
    """On window open: connect with the saved pairing ('' when nothing is saved)."""
    if _S.client is not None or pairing.load_pairing() is None:
        return ""
    return connect("")


def forget() -> str:
    disconnect()
    removed = pairing.clear_pairing()
    return "Tymeline: saved token removed. Paste a token and Connect to pair again." if removed else "Tymeline: no saved token."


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
    out: list[tuple[str, str]] = []
    while True:
        try:
            out.append(_S.lines.get_nowait())
        except queue.Empty:
            break
    return out


def status_text() -> str:
    client = _S.client
    if client is None:
        return "Not connected"
    state = client.state
    where = _S.token.url if _S.token else ""
    if state == CONNECTED:
        return f"Connected to {where}"
    if state == CONNECTING:
        return f"Connecting to {where} ..."
    if state == STOPPED_UNAUTHORIZED:
        return "Token refused. Paste a new token and Connect."
    if state == STOPPED_UNTRUSTED:
        return "Refused: that token points outside Tymeline."
    return "Not connected"


def disconnect() -> str:
    client, _S.client = _S.client, None
    if client is not None:
        client.stop(timeout=0)
        return "Tymeline: disconnected."
    return ""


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
                lines.append(f"first values: {list(col)[:3]!r}")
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
    state = "running" if timer_alive() else "NOT running (Send waits for the agent instead)"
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

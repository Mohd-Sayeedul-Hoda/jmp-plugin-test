"""The REPL's input: plain text is chat for the model, /command goes to the add-in."""

import importlib.util
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
spec = importlib.util.spec_from_file_location("ws_repl", ROOT / "scripts" / "ws_repl.py")
repl = importlib.util.module_from_spec(spec)
spec.loader.exec_module(repl)


class Agent:
    def __init__(self):
        self.turns, self.history = [], []

    def turn(self, text):
        self.turns.append(text)


class Gateway:
    def __init__(self, agent=None, connected=True):
        self.agent, self.ws, self.hello = agent, object() if connected else None, None
        self.calls = []

    def call(self, command, payload=None):
        self.calls.append((command, payload))
        return {"type": "response", "payload": {"ok": True}}

    def send(self, frame):
        self.calls.append(("send", frame))


def test_plain_text_goes_to_the_model_even_if_it_starts_with_a_command_word():
    gw = Gateway(Agent())
    assert repl.run_line(gw, "status of the table please, and draw a bar chart", "tok")
    assert repl.run_line(gw, "export the summary", "tok")
    assert gw.agent.turns == ["status of the table please, and draw a bar chart", "export the summary"]
    assert gw.calls == []


def test_slash_commands_go_to_the_add_in():
    gw = Gateway(Agent())
    repl.run_line(gw, "/status", "tok")
    repl.run_line(gw, "/extract Temperature", "tok")
    repl.run_line(gw, '/raw summarize {"columns":["Temperature"]}', "tok")
    assert gw.calls == [("get_status", None), ("extract", {"columns": ["Temperature"]}),
                        ("summarize", {"columns": ["Temperature"]})]
    assert gw.agent.turns == []


def test_ask_quit_help_and_unknown(capsys):
    gw = Gateway(Agent())
    repl.run_line(gw, "/ask draw something", "tok")
    assert gw.agent.turns == ["draw something"]
    assert repl.run_line(gw, "/quit", "tok") is False
    assert repl.run_line(gw, "quit", "tok") is False
    repl.run_line(gw, "/help", "tok")
    repl.run_line(gw, "/nope", "tok")
    out = capsys.readouterr().out
    assert "Commands start with /" in out and "Unknown command /nope" in out


def test_chat_without_a_model_or_add_in_explains(capsys):
    repl.run_line(Gateway(agent=None), "hello", "tok")
    repl.run_line(Gateway(Agent(), connected=False), "hello", "tok")
    out = capsys.readouterr().out
    assert "No model is configured" in out and "No add-in connected yet" in out

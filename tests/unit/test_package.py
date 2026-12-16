"""What goes into Tymeline.jmpaddin, and whether the JSL and Python still agree.

A passing build is not a JMP runtime test: this only checks the files JMP needs are
in the package, the menu points at a file that exists, and every tymeline_entry
function the JSL calls exists in jmp_entry.
"""

import hashlib
import importlib.util
import re
import zipfile
from pathlib import Path

import pytest

from jmp_agent import jmp_entry
from jmp_agent.version import PLUGIN_VERSION

ROOT = Path(__file__).resolve().parents[2]


def _load_builder():
    spec = importlib.util.spec_from_file_location("build_addin", ROOT / "tools" / "build_addin.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture(scope="module")
def built(tmp_path_factory):
    tmp = tmp_path_factory.mktemp("addin")
    builder = _load_builder()
    out = tmp / "Tymeline.jmpaddin"
    builder.build(out=out, stage=tmp / "stage")
    return builder, out, tmp


def names(path):
    with zipfile.ZipFile(path) as zf:
        return set(zf.namelist())


def read(path, name):
    with zipfile.ZipFile(path) as zf:
        return zf.read(name)


def test_root_files_and_bundled_python(built):
    _, out, _ = built
    got = names(out)
    for required in ("addin.def", "addin.jmpcust", "addinLoad.jsl", "addinUnload.jsl", "connection.jsl",
                     "python/jmp_agent/jmp_entry.py", "python/jmp_agent/ws_poll.py",
                     "python/websockets/__init__.py", "python/websockets/client.py"):
        assert required in got, required
    assert "tymeline.jsl" not in got  # the old chat window is not shipped
    assert not [n for n in got if n.endswith((".pyc", ".so", ".pyd")) or "__pycache__" in n]


def test_addin_def_loads_at_startup_and_matches_the_python_version(built):
    _, out, _ = built
    lines = dict(line.split("=", 1) for line in read(out, "addin.def").decode().splitlines() if "=" in line)
    assert lines["id"] == "com.tymeline.jmp"
    assert lines["autoLoad"] == "1"
    major_minor = ".".join(PLUGIN_VERSION.split(".")[:2])
    assert lines["addinVersion"] == major_minor


def test_menu_is_connection_and_points_at_a_packaged_file(built):
    _, out, _ = built
    xml = read(out, "addin.jmpcust").decode("utf-16")
    assert "<jm:caption>Connection…</jm:caption>" in xml
    assert "Open Tymeline Agent" not in xml
    actions = re.findall(r"\$ADDIN_HOME\(com\.tymeline\.jmp\)\\([^<]+)</jm:action>", xml)
    assert actions == ["connection.jsl"]
    assert set(actions) <= names(out)


def test_build_is_reproducible(built):
    builder, out, tmp = built
    again = tmp / "again.jmpaddin"
    builder.build(out=again, stage=tmp / "stage2")
    assert hashlib.sha256(out.read_bytes()).digest() == hashlib.sha256(again.read_bytes()).digest()
    with zipfile.ZipFile(out) as zf:
        assert {i.date_time for i in zf.infolist()} == {builder.FIXED_TIME}


def _jsl(name):
    return (ROOT / "jmp" / name).read_text(encoding="utf-8")


def test_every_python_call_in_the_jsl_exists():
    called = set()
    for name in ("addinLoad.jsl", "addinUnload.jsl", "connection.jsl"):
        called |= set(re.findall(r"tymeline_entry\.(\w+)\(", _jsl(name)))
    # ::tymDo( "x" ) calls tymeline_entry.x() through Eval Insert.
    called |= set(re.findall(r'::tymDo\( "(\w+)" \)', _jsl("addinLoad.jsl")))
    called.discard("^action^")
    assert {"setup", "start", "tick", "connect", "shutdown", "diagnostics",
            "disconnect", "reconnect", "forget"} <= called
    missing = [fn for fn in called if not callable(getattr(jmp_entry, fn, None))]
    assert missing == []


def test_timer_is_guarded_by_generation_and_never_blocks():
    load = _jsl("addinLoad.jsl")
    assert "gen == ::tymGen & ::tymAlive == 1" in load
    assert "If( ::tymInTick == 1, Return( 0 ) );" in load
    # Exactly one place schedules work, with the load's generation substituted in.
    assert len(re.findall(r"\bSchedule\( ", load)) == 1
    # The window's On Close only forgets the window; it never disconnects.
    on_close = re.search(r"<<On Close\((.*?)\),\n", load, re.S).group(1)
    assert "disconnect" not in on_close and "shutdown" not in on_close
    unload = _jsl("addinUnload.jsl")
    assert "::tymAlive = 0;" in unload and "tymeline_entry.shutdown()" in unload

"""Build dist/Tymeline.jmpaddin (and the same files unpacked in dist/Tymeline/).

A .jmpaddin is a zip. JMP installs it when you double-click it or open it with
File > Open. Layout:

    addin.def          id com.tymeline.jmp, name, minimum JMP version, autoLoad=1
    addin.jmpcust      the Add-Ins > Tymeline > Connection... menu (UTF-16, as JMP writes it)
    addinLoad.jsl      JMP runs it at install and every start: starts the timer that
                       keeps the connection to Tymeline alive while JMP runs
    addinUnload.jsl    exit script: stops the connection when the add-in is disabled
                       or JMP exits (the name still to be confirmed on real JMP)
    connection.jsl     the Connection window: pair, status, Disconnect, Forget
    python/jmp_agent/  this repo's src/jmp_agent
    python/websockets/ copied from the Python running this script, without compiled
                       speedups, so JMP needs no internet access and no jpip

Every entry gets the same fixed timestamp, so building the same sources with the
same websockets gives the same bytes (and the same sha256) every time.

Run with the project's Python, the one that has websockets installed:

    .venv/bin/python tools/build_addin.py          (Linux, macOS)
    .venv\\Scripts\\python tools\\build_addin.py     (Windows)
"""

from __future__ import annotations

import importlib.util
import shutil
import sys
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DIST = ROOT / "dist"
STAGE = DIST / "Tymeline"
OUT = DIST / "Tymeline.jmpaddin"

SKIP_SUFFIXES = {".pyc", ".pyo", ".so", ".pyd", ".c", ".dylib"}


def copy_package(src: Path, dest: Path) -> int:
    count = 0
    for path in sorted(src.rglob("*")):
        rel = path.relative_to(src)
        if "__pycache__" in rel.parts or path.suffix in SKIP_SUFFIXES or path.is_dir():
            continue
        target = dest / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(path, target)
        count += 1
    return count


# Files from jmp/ copied to the package root as they are.
JSL_FILES = ("addinLoad.jsl", "addinUnload.jsl", "connection.jsl")
# 1980-01-01 is the earliest time a zip can hold.
FIXED_TIME = (1980, 1, 1, 0, 0, 0)


def build(out: Path = OUT, stage: Path = STAGE) -> tuple[int, int, str]:
    """Stage the files and write the .jmpaddin. Returns (our files, websockets files, its version)."""
    import websockets

    if stage.exists():
        shutil.rmtree(stage)
    stage.mkdir(parents=True)

    jmp_dir = ROOT / "jmp"
    shutil.copy2(jmp_dir / "addin.def", stage / "addin.def")
    for name in JSL_FILES:
        shutil.copy2(jmp_dir / name, stage / name)
    # JMP reads the menu file as UTF-16 (its own add-in builder writes it that way).
    xml = (jmp_dir / "addin.jmpcust.xml").read_text(encoding="utf-8")
    (stage / "addin.jmpcust").write_bytes(xml.encode("utf-16"))

    n_ours = copy_package(ROOT / "src" / "jmp_agent", stage / "python" / "jmp_agent")
    ws_src = Path(websockets.__file__).resolve().parent
    n_ws = copy_package(ws_src, stage / "python" / "websockets")

    out.parent.mkdir(parents=True, exist_ok=True)
    if out.exists():
        out.unlink()
    with zipfile.ZipFile(out, "w") as zf:
        for path in sorted(stage.rglob("*")):
            if path.is_file():
                info = zipfile.ZipInfo(path.relative_to(stage).as_posix(), date_time=FIXED_TIME)
                info.compress_type = zipfile.ZIP_DEFLATED
                info.external_attr = 0o644 << 16
                zf.writestr(info, path.read_bytes())
    return n_ours, n_ws, websockets.__version__


def main() -> int:
    if importlib.util.find_spec("websockets") is None:
        print("websockets is not installed in this Python. Run: pip install websockets", file=sys.stderr)
        return 1
    n_ours, n_ws, ws_version = build()
    print(f"jmp_agent: {n_ours} files; websockets {ws_version}: {n_ws} files")
    print(f"Built {OUT} ({OUT.stat().st_size // 1024} KiB)")
    return 0


if __name__ == "__main__":
    sys.exit(main())

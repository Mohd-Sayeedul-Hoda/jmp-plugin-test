"""Build dist/Tymeline.jmpaddin (and the same files unpacked in dist/Tymeline/).

A .jmpaddin is a zip. JMP installs it when you double-click it or open it with
File > Open. Layout:

    addin.def          id com.tymeline.jmp, name, minimum JMP version
    addin.jmpcust      the Add-Ins > Tymeline menu (UTF-16, as JMP writes it)
    tymeline.jsl       the chat window
    python/jmp_agent/  this repo's src/jmp_agent
    python/websockets/ copied from the Python running this script, without compiled
                       speedups, so JMP needs no internet access and no jpip

Run with the project's Python, the one that has websockets installed:

    .venv/bin/python tools/build_addin.py          (Linux, macOS)
    .venv\\Scripts\\python tools\\build_addin.py     (Windows)
"""

from __future__ import annotations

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


def main() -> int:
    try:
        import websockets
    except ImportError:
        print("websockets is not installed in this Python. Run: pip install websockets", file=sys.stderr)
        return 1

    if STAGE.exists():
        shutil.rmtree(STAGE)
    STAGE.mkdir(parents=True)

    jmp_dir = ROOT / "jmp"
    shutil.copy2(jmp_dir / "addin.def", STAGE / "addin.def")
    shutil.copy2(jmp_dir / "tymeline.jsl", STAGE / "tymeline.jsl")
    # JMP reads the menu file as UTF-16 (its own add-in builder writes it that way).
    xml = (jmp_dir / "addin.jmpcust.xml").read_text(encoding="utf-8")
    (STAGE / "addin.jmpcust").write_bytes(xml.encode("utf-16"))

    n_ours = copy_package(ROOT / "src" / "jmp_agent", STAGE / "python" / "jmp_agent")
    ws_src = Path(websockets.__file__).resolve().parent
    n_ws = copy_package(ws_src, STAGE / "python" / "websockets")

    DIST.mkdir(exist_ok=True)
    if OUT.exists():
        OUT.unlink()
    with zipfile.ZipFile(OUT, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for path in sorted(STAGE.rglob("*")):
            if path.is_file():
                zf.write(path, path.relative_to(STAGE).as_posix())

    print(f"jmp_agent: {n_ours} files; websockets {websockets.__version__}: {n_ws} files")
    print(f"Built {OUT} ({OUT.stat().st_size // 1024} KiB)")
    return 0


if __name__ == "__main__":
    sys.exit(main())

"""Chat messages for the Tymeline window: the agent's markdown as blocks JSL can draw.

JMP has no HTML view in a plain window, but a Text Box draws a small markup
(<b>, <i>, <font face/color>). This module turns a reply into a list of blocks, each
one Text Box in a chat window (development; the shipping add-in has no chat window):

    {"kind": "h",    "level": 1-3, "markup": "..."}       heading
    {"kind": "p",    "markup": "..."}                      paragraph (lines joined)
    {"kind": "li",   "level": 0.., "bullet": "•"|"3.", "markup": "..."}
    {"kind": "code", "text": "..."}                        fenced code or a table, monospace, no markup
    {"kind": "rule"}

Inline: **bold**, __bold__, *italic*, _italic_, `code`, [text](url) -> text (url).
Everything else is escaped, so the agent's text can never inject markup.
"""

from __future__ import annotations

import json
import re
from typing import Any

MONO = "Consolas"
CODE_COLOR = "#a31515"

_FENCE = re.compile(r"^\s*(```|~~~)")
_HEADING = re.compile(r"^\s{0,3}(#{1,6})\s+(.*?)\s*#*\s*$")
_BULLET = re.compile(r"^(\s*)[-*+]\s+(.*)$")
_ORDERED = re.compile(r"^(\s*)(\d{1,3})[.)]\s+(.*)$")
_RULE = re.compile(r"^\s{0,3}([-*_])(\s*\1){2,}\s*$")
_TABLE_SEP = re.compile(r"^\s*\|?\s*:?-{2,}:?\s*(\|\s*:?-{2,}:?\s*)*\|?\s*$")

# Inline tokens, tried left to right at each position.
_INLINE = re.compile(
    r"(?P<code>`+)(?P<code_body>.+?)(?P=code)"
    r"|\*\*(?P<b1>(?=\S).+?(?<=\S))\*\*"
    r"|__(?P<b2>(?=\S).+?(?<=\S))__"
    r"|\*(?P<i1>(?=[^\s*]).+?(?<=[^\s*]))\*"
    r"|(?<![\w])_(?P<i2>(?=[^\s_]).+?(?<=[^\s_]))_(?![\w])"
    r"|\[(?P<link_text>[^\]]+)\]\((?P<link_url>[^)\s]+)\)"
)


def escape(text: str) -> str:
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def inline(text: str) -> str:
    """Markdown inline syntax -> JMP Text Box markup, with all other text escaped."""
    out: list[str] = []
    pos = 0
    for m in _INLINE.finditer(text):
        out.append(escape(text[pos:m.start()]))
        if m.group("code") is not None:
            out.append(f'<font face="{MONO}" color="{CODE_COLOR}">{escape(m.group("code_body").strip())}</font>')
        elif m.group("b1") is not None or m.group("b2") is not None:
            out.append(f"<b>{inline(m.group('b1') or m.group('b2'))}</b>")
        elif m.group("i1") is not None or m.group("i2") is not None:
            out.append(f"<i>{inline(m.group('i1') or m.group('i2'))}</i>")
        else:
            label, url = m.group("link_text"), m.group("link_url")
            out.append(f"<u>{inline(label)}</u>" + (f" ({escape(url)})" if url != label else ""))
        pos = m.end()
    out.append(escape(text[pos:]))
    return "".join(out)


def _table_text(rows: list[str]) -> str:
    """A markdown table as aligned monospace text."""
    cells = [[c.strip() for c in r.strip().strip("|").split("|")] for r in rows if not _TABLE_SEP.match(r)]
    width = max(len(r) for r in cells)
    cells = [r + [""] * (width - len(r)) for r in cells]
    # Inline markup means nothing in monospace: drop the markers, keep the words.
    cells = [[re.sub(r"(\*\*|__|`)", "", c) for c in r] for r in cells]
    sizes = [max(len(r[i]) for r in cells) for i in range(width)]
    lines = ["  ".join(c.ljust(sizes[i]) for i, c in enumerate(r)).rstrip() for r in cells]
    if len(lines) > 1:
        lines.insert(1, "  ".join("-" * s for s in sizes))
    return "\n".join(lines)


def blocks(text: str) -> list[dict[str, Any]]:
    """Split markdown into the blocks the window draws."""
    out: list[dict[str, Any]] = []
    para: list[str] = []
    lines = (text or "").replace("\r\n", "\n").replace("\r", "\n").split("\n")

    def flush() -> None:
        if para:
            out.append({"kind": "p", "markup": inline(" ".join(s.strip() for s in para))})
            para.clear()

    i = 0
    while i < len(lines):
        line = lines[i]
        if _FENCE.match(line):
            flush()
            fence = _FENCE.match(line).group(1)
            body: list[str] = []
            i += 1
            while i < len(lines) and not lines[i].strip().startswith(fence):
                body.append(lines[i])
                i += 1
            out.append({"kind": "code", "text": "\n".join(body).rstrip("\n")})
            i += 1
            continue
        if not line.strip():
            flush()
            i += 1
            continue
        if "|" in line and i + 1 < len(lines) and _TABLE_SEP.match(lines[i + 1]):
            flush()
            rows = [line]
            i += 1
            while i < len(lines) and "|" in lines[i] and lines[i].strip():
                rows.append(lines[i])
                i += 1
            out.append({"kind": "code", "text": _table_text(rows)})
            continue
        if _RULE.match(line):
            flush()
            out.append({"kind": "rule"})
            i += 1
            continue
        m = _HEADING.match(line)
        if m:
            flush()
            out.append({"kind": "h", "level": min(len(m.group(1)), 3), "markup": inline(m.group(2))})
            i += 1
            continue
        m = _BULLET.match(line) or _ORDERED.match(line)
        if m:
            flush()
            ordered = m.re is _ORDERED
            indent = len(m.group(1).expandtabs(4))
            item = m.group(3) if ordered else m.group(2)
            # Lazy continuation lines belong to the item.
            i += 1
            while (
                i < len(lines) and lines[i].strip()
                and not (_BULLET.match(lines[i]) or _ORDERED.match(lines[i]) or _HEADING.match(lines[i]) or _FENCE.match(lines[i]))
            ):
                item += " " + lines[i].strip()
                i += 1
            out.append({
                "kind": "li",
                "level": min(indent // 2, 4),
                "bullet": f"{m.group(2)}." if ordered else "•",
                "markup": inline(item.strip()),
            })
            continue
        para.append(line)
        i += 1
    flush()
    return out


# Roles the window knows: user, agent, error, system, progress.
def message(role: str, text: str) -> dict[str, Any]:
    if role in ("agent", "error"):
        return {"role": role, "blocks": blocks(text)}
    return {"role": role, "text": text}


def to_json(items: list[tuple[str, str]]) -> str:
    return json.dumps([message(role, text) for role, text in items], ensure_ascii=False)


_PREFIXES = (("Agent: ", "agent"), ("Tymeline: ", "system"), ("You: ", "user"))


def classify(line: str) -> tuple[str, str]:
    """An old-style chat line ('Agent: ...', 'Tymeline: ...') -> (role, text)."""
    for prefix, role in _PREFIXES:
        if line.startswith(prefix):
            return role, line[len(prefix):]
    if line.startswith("Agent ("):
        return "error", line
    if line.lstrip().startswith("..."):
        return "progress", line.strip().lstrip(".").strip()
    return "system", line

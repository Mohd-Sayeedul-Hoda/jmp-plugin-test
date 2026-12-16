import json

from jmp_agent import chat_render as cr


def test_inline_markup_and_escaping():
    assert cr.inline("**bold** and *it* and `x<1`") == (
        '<b>bold</b> and <i>it</i> and <font face="Consolas" color="#a31515">x&lt;1</font>'
    )
    assert cr.inline("a < b & <script>") == "a &lt; b &amp; &lt;script&gt;"
    assert cr.inline("snake_case_name stays") == "snake_case_name stays"
    assert cr.inline("[docs](https://x.y)") == "<u>docs</u> (https://x.y)"


def test_blocks_from_the_screenshot_reply():
    text = (
        "I can't create charts. No **charting** ops are available.\n\n"
        "If you'd like, for example:\n"
        "- Fill missing values in a column (optionally grouped)\n"
        "- Convert a character column\n"
        "  that holds numbers\n"
        "1. first\n"
        "2) second\n\n"
        "## Next\n"
        "```\nprint(1)\n```\n"
        "| col | n |\n|---|---|\n| Temp | 3 |\n"
        "---"
    )
    b = cr.blocks(text)
    assert [x["kind"] for x in b] == ["p", "p", "li", "li", "li", "li", "h", "code", "code", "rule"]
    assert b[0]["markup"] == "I can't create charts. No <b>charting</b> ops are available."
    assert b[3]["markup"] == "Convert a character column that holds numbers"
    assert b[4]["bullet"] == "1." and b[5]["bullet"] == "2."
    assert b[6] == {"kind": "h", "level": 2, "markup": "Next"}
    assert b[7]["text"] == "print(1)"
    assert b[8]["text"].splitlines() == ["col   n", "----  -", "Temp  3"]


def test_nested_list_level():
    b = cr.blocks("- a\n  - b\n    - c")
    assert [x["level"] for x in b] == [0, 1, 2]


def test_messages_and_classify():
    out = json.loads(cr.to_json([("agent", "**hi**"), ("system", "connected"), ("progress", "Thinking")]))
    assert out[0] == {"role": "agent", "blocks": [{"kind": "p", "markup": "<b>hi</b>"}]}
    assert out[1] == {"role": "system", "text": "connected"}
    assert cr.classify("Tymeline: not connected.") == ("system", "not connected.")
    assert cr.classify("Agent (timeout): slow") == ("error", "Agent (timeout): slow")
    assert cr.classify("   ... Reading table") == ("progress", "Reading table")

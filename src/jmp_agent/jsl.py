"""JSL text helpers shared by jmp_host (writes) and reports (report scripts).

Every user-supplied string (column names, titles, values) goes into JSL through
``jsl_str``. Nothing else is allowed to build a JSL string literal.
"""

from __future__ import annotations

import math
from typing import Any

from jmp_agent.table import is_missing


def jsl_str(value: str) -> str:
    """A JSL string literal. JSL escapes start with \\! ."""
    out = (
        str(value)
        .replace("\\", "\\!\\")
        .replace('"', '\\!"')
        .replace("\r", "\\!r")
        .replace("\n", "\\!n")
        .replace("\t", "\\!t")
    )
    return f'"{out}"'


def jsl_number(value: Any) -> str:
    if is_missing(value):
        return "."
    f = float(value)
    if math.isnan(f) or math.isinf(f):
        return "."
    return repr(f)


def table_ref(name: str | None) -> str:
    return f"Data Table( {jsl_str(name)} )" if name else "Current Data Table()"


def col_ref(name: str, table_var: str = "tymDt") -> str:
    """A reference to a column of the table held in ``table_var``.

    Unverified in JMP: whether every platform's role list (Graph Builder's
    Variables( X( ... ) ) in particular) accepts Column( dt, "name" ). If JMP
    refuses it, switch this one function to the name literal form, e.g.
    ``':' + jsl_str(name) + 'n'`` (JMP 16+), which also goes through jsl_str.
    """
    return f"Column( {table_var}, {jsl_str(name)} )"

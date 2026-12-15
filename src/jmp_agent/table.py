"""A small in-memory data table with JMP's column vocabulary.

Used by MemoryBackend (tests, demo mode) and as the reference implementation of
jmp_ops_v1. Missing values are None; a float NaN read from anywhere is treated as
missing too, as JMP does for numeric columns.
"""

from __future__ import annotations

import copy
import csv
import io
import math
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

NUMERIC = "Numeric"
CHARACTER = "Character"
CONTINUOUS = "Continuous"
NOMINAL = "Nominal"
ORDINAL = "Ordinal"
MODELING_TYPES = (CONTINUOUS, ORDINAL, NOMINAL)


def is_missing(value: Any) -> bool:
    if value is None:
        return True
    if isinstance(value, float) and math.isnan(value):
        return True
    return isinstance(value, str) and value.strip() == ""


@dataclass
class Column:
    name: str
    data_type: str
    modeling_type: str
    values: list[Any]
    # The column's name when it was read from JMP, before a plan ran (None for a
    # column an op created). JmpBackend matches columns by it across renames.
    origin: str | None = None

    def n_missing(self) -> int:
        return sum(1 for v in self.values if is_missing(v))

    def meta(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "data_type": self.data_type,
            "modeling_type": self.modeling_type,
            "n_missing": self.n_missing(),
        }


@dataclass
class Table:
    name: str
    columns: list[Column] = field(default_factory=list)
    selected_columns: list[str] = field(default_factory=list)
    document: str = ""
    # Set by ops so JmpBackend can turn the in-memory result into JMP writes:
    # renames in plan order as (old, new); row_order[i] = the original row index now
    # at position i after a sort (None = rows never moved).
    renames: list[tuple[str, str]] = field(default_factory=list)
    row_order: list[int] | None = None

    @property
    def n_rows(self) -> int:
        return len(self.columns[0].values) if self.columns else 0

    def column(self, name: str) -> Column | None:
        for c in self.columns:
            if c.name == name:
                return c
        return None

    def has(self, name: str) -> bool:
        return self.column(name) is not None

    def add_column(self, col: Column) -> None:
        if self.columns and len(col.values) != self.n_rows:
            raise ValueError(f"column {col.name} has {len(col.values)} rows, table has {self.n_rows}")
        self.columns.append(col)

    def remove_column(self, name: str) -> None:
        self.columns = [c for c in self.columns if c.name != name]

    def unique_name(self, wanted: str) -> str:
        """JMP-style: a clash gets ' 2', ' 3', ..."""
        if not self.has(wanted):
            return wanted
        n = 2
        while self.has(f"{wanted} {n}"):
            n += 1
        return f"{wanted} {n}"

    def snapshot(self, only: list[str] | None = None) -> dict[str, Any]:
        """Metadata only. Row values never leave the workstation through this."""
        cols = self.columns if not only else [self.column(n) for n in only]
        return {
            "table": self.name,
            "n_rows": self.n_rows,
            "n_cols": len(self.columns),
            "columns": [c.meta() for c in cols if c is not None],
            "selected_columns": list(self.selected_columns),
        }

    def clone(self) -> "Table":
        return copy.deepcopy(self)

    def to_csv(self) -> str:
        buf = io.StringIO()
        w = csv.writer(buf, lineterminator="\n")
        w.writerow([c.name for c in self.columns])
        for i in range(self.n_rows):
            w.writerow(["" if is_missing(c.values[i]) else _fmt(c.values[i]) for c in self.columns])
        return buf.getvalue()

    @classmethod
    def from_csv(cls, path: str | Path, name: str | None = None) -> "Table":
        p = Path(path)
        return cls.from_csv_text(p.read_text(encoding="utf-8-sig"), name or p.stem, document=p.name)

    @classmethod
    def from_csv_text(cls, text: str, name: str, document: str = "") -> "Table":
        rows = list(csv.reader(io.StringIO(text)))
        if not rows:
            return cls(name=name, document=document)
        header, body = rows[0], rows[1:]
        table = cls(name=name, document=document or f"{name}.csv")
        for j, col_name in enumerate(header):
            raw = [r[j] if j < len(r) else "" for r in body]
            table.columns.append(_infer_column(col_name, raw))
        return table


def parse_number(value: Any) -> float | None:
    """A number, or None if the value is missing or not numeric."""
    if is_missing(value):
        return None
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    try:
        f = float(str(value).strip().replace(",", ""))
    except ValueError:
        return None
    return None if math.isnan(f) or math.isinf(f) else f


def _infer_column(name: str, raw: list[str]) -> Column:
    present = [v for v in raw if not is_missing(v)]
    if present and all(parse_number(v) is not None for v in present):
        values = [parse_number(v) for v in raw]
        return Column(name, NUMERIC, CONTINUOUS, values)
    return Column(name, CHARACTER, NOMINAL, [None if is_missing(v) else v for v in raw])


def _fmt(value: Any) -> str:
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value)

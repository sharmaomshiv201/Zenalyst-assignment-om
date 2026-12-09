"""The rules of the service as plain functions. Nothing here touches the database or the network.

The same constants feed the SQL that checks and builds run (see sqlcast.py), and tests/db proves that SQL and
these reference functions agree on a large set of awkward values.

Conventions
- A value is trimmed of WS characters before anything else.
- "Empty" means missing, only whitespace, or (after trimming) equal to one of the column's empty_values.
- Limits that keep casts safe: integers up to 18 digits (fits bigint), decimals up to 60 characters.
"""
from __future__ import annotations

import datetime as dt
import re
from dataclasses import dataclass, field, replace
from typing import Iterable, Sequence

WS = " \t\n\r\f\v "

TYPES = ("text", "integer", "decimal", "date", "boolean")
MEANINGS = (
    "student_id", "student_name", "class", "section", "date_of_birth", "admission_date", "house",
    "class_teacher", "room", "class_strength", "date", "attendance_status", "subject", "exam", "exam_date",
    "marks", "max_marks", "remarks", "other",
)

INT_CORE = r"[+-]?[0-9]+"
DEC_CORE = r"[+-]?(?:[0-9]+(?:\.[0-9]+)?|\.[0-9]+)"
LEADING_ZERO_CORE = r"[+-]?0[0-9]"
MAX_INT_DIGITS = 18
MAX_DEC_LENGTH = 60
TRUE_WORDS = ("y", "yes", "true", "t", "1")
FALSE_WORDS = ("n", "no", "false", "f", "0")
MONTHS = ("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec")


@dataclass(frozen=True)
class DateFormat:
    """Fixed-width date layout. Positions are 1-based (start, length), matching SQL substr()."""
    core: str
    year: tuple[int, int]
    month: tuple[int, int]
    day: tuple[int, int]
    month_is_name: bool = False
    day_month_swappable: bool = False


DATE_FORMATS: dict[str, DateFormat] = {
    "DD/MM/YYYY": DateFormat(r"[0-9]{2}/[0-9]{2}/[0-9]{4}", (7, 4), (4, 2), (1, 2), day_month_swappable=True),
    "MM/DD/YYYY": DateFormat(r"[0-9]{2}/[0-9]{2}/[0-9]{4}", (7, 4), (1, 2), (4, 2), day_month_swappable=True),
    "DD-MM-YYYY": DateFormat(r"[0-9]{2}-[0-9]{2}-[0-9]{4}", (7, 4), (4, 2), (1, 2), day_month_swappable=True),
    "MM-DD-YYYY": DateFormat(r"[0-9]{2}-[0-9]{2}-[0-9]{4}", (7, 4), (1, 2), (4, 2), day_month_swappable=True),
    "YYYY-MM-DD": DateFormat(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", (1, 4), (6, 2), (9, 2)),
    "DD-Mon-YYYY": DateFormat(r"[0-9]{2}-[A-Za-z]{3}-[0-9]{4}", (8, 4), (4, 3), (1, 2), month_is_name=True),
}

# ---------------------------------------------------------------------------------------------- values


def trim(value: str) -> str:
    return value.strip(WS)


def is_empty(raw: str | None, empty_values: Iterable[str] = ()) -> bool:
    if raw is None:
        return True
    t = trim(raw)
    return t == "" or t in set(empty_values)


def try_date(y: int, m: int, d: int) -> dt.date | None:
    if not (1 <= y <= 9999 and 1 <= m <= 12 and d >= 1):
        return None
    try:
        return dt.date(y, m, d)
    except ValueError:
        return None


def _slice(t: str, pos: tuple[int, int]) -> str:
    return t[pos[0] - 1: pos[0] - 1 + pos[1]]


def parse_date(t: str, fmt: str) -> dt.date | None:
    f = DATE_FORMATS[fmt]
    if not re.fullmatch(f.core, t):
        return None
    y, d = int(_slice(t, f.year)), int(_slice(t, f.day))
    if f.month_is_name:
        name = _slice(t, f.month).lower()
        m = MONTHS.index(name) + 1 if name in MONTHS else 0
    else:
        m = int(_slice(t, f.month))
    return try_date(y, m, d)


def date_is_ambiguous(t: str, fmt: str) -> bool:
    """True when t is valid under fmt and is also a valid date with day and month swapped."""
    f = DATE_FORMATS[fmt]
    if not f.day_month_swappable or parse_date(t, fmt) is None:
        return False
    y, m, d = int(_slice(t, f.year)), int(_slice(t, f.month)), int(_slice(t, f.day))
    return try_date(y, d, m) is not None


def cast_value(raw: str, type_: str, fmt: str | None = None) -> tuple[bool, object]:
    """Convert a trimmed, non-empty value. Returns (converted, value). Reference for the SQL casts."""
    t = trim(raw)
    if type_ == "text":
        return True, t
    if type_ == "integer":
        if re.fullmatch(INT_CORE, t) and len(t.lstrip("+-").lstrip("0")) <= MAX_INT_DIGITS:
            return True, int(t)
        return False, None
    if type_ == "decimal":
        if re.fullmatch(DEC_CORE, t) and len(t) <= MAX_DEC_LENGTH:
            return True, t
        return False, None
    if type_ == "boolean":
        low = t.lower()
        if low in TRUE_WORDS:
            return True, True
        if low in FALSE_WORDS:
            return True, False
        return False, None
    if type_ == "date":
        if fmt not in DATE_FORMATS:
            return False, None
        d = parse_date(t, fmt)
        return (True, d) if d else (False, None)
    raise ValueError(f"unknown type {type_!r}")


def has_leading_zero(t: str) -> bool:
    return re.match(LEADING_ZERO_CORE, trim(t)) is not None


# ---------------------------------------------------------------------------------------------- designs


@dataclass(frozen=True)
class Column:
    source_name: str
    meaning: str
    type: str
    can_be_empty: bool
    part_of_id: bool
    format: str | None = None
    empty_values: tuple[str, ...] = ()
    confidence: float | None = None

    def design(self) -> tuple:
        """What makes two columns the same design. Confidence is advice, not design."""
        return (self.source_name, self.meaning, self.type, self.format if self.type == "date" else None,
                self.can_be_empty, self.part_of_id, tuple(sorted(set(self.empty_values))))

    def to_dict(self) -> dict:
        out = {"source_name": self.source_name, "meaning": self.meaning, "type": self.type,
               "can_be_empty": self.can_be_empty, "part_of_id": self.part_of_id,
               "empty_values": list(self.empty_values)}
        if self.type == "date" and self.format:
            out["format"] = self.format
        if self.confidence is not None:
            out["confidence"] = self.confidence
        return out

    @staticmethod
    def from_dict(d: dict) -> "Column":
        return Column(d["source_name"], d["meaning"], d["type"], d["can_be_empty"], d["part_of_id"],
                      d.get("format"), tuple(d.get("empty_values") or ()), d.get("confidence"))


def same_design(a: Sequence[Column], b: Sequence[Column]) -> bool:
    return sorted(c.design() for c in a) == sorted(c.design() for c in b)


@dataclass(frozen=True)
class Change:
    change_type: str | None          # None: nothing changed
    needs_person: bool = False


def classify_change(old: Sequence[Column] | None, new: Sequence[Column]) -> Change:
    """Compare a design with the latest saved one, matching columns by source_name."""
    if old is None:
        return Change("first_version")
    old_by = {c.source_name: c for c in old}
    new_by = {c.source_name: c for c in new}
    removed = [c for n, c in old_by.items() if n not in new_by]
    added = [c for n, c in new_by.items() if n not in old_by]
    changed = [(old_by[n], new_by[n]) for n in old_by if n in new_by and old_by[n].design() != new_by[n].design()]
    if not (removed or added or changed):
        return Change(None)

    renamed: dict[str, str] = {}
    if added and not removed and not changed:
        ctype = "column_added"
    elif removed and not added and not changed:
        ctype = "column_removed"
    elif len(removed) == 1 and len(added) == 1 and not changed and \
            (removed[0].meaning, removed[0].type) == (added[0].meaning, added[0].type):
        ctype = "column_renamed"
        renamed[removed[0].source_name] = added[0].source_name
    elif not added and not removed and changed and all(
            o.type == "integer" and n.type == "decimal" and replace(o, type="decimal").design() == n.design()
            for o, n in changed):
        ctype = "type_widened"
    else:
        ctype = "other"

    lost_required = any(not c.can_be_empty for c in removed if c.source_name not in renamed)
    old_ids = {renamed.get(c.source_name, c.source_name) for c in old if c.part_of_id}
    new_ids = {c.source_name for c in new if c.part_of_id}
    return Change(ctype, ctype == "other" or lost_required or old_ids != new_ids)


# ---------------------------------------------------------------------------------------------- checks

DATA_CHECKS = frozenset({"column_exists", "type_cast", "not_empty", "id_unique", "id_not_empty", "id_present"})
JUDGEMENT_CHECKS = frozenset({"leading_zeros", "date_ambiguous"})
MAX_FAILURE_RATE_PER_MILLE = 1          # 0.1%: failed / checked <= 1/1000
SAMPLE_SIZE = 10


@dataclass
class CheckResult:
    check: str
    column: str | None
    passed: bool
    checked: int
    failed: int
    sample_rows: list[dict] = field(default_factory=list)

    @property
    def failure_rate(self) -> float:
        return self.failed / self.checked if self.checked else 0.0

    def to_dict(self) -> dict:
        return {"check": self.check, "column": self.column, "passed": self.passed, "checked": self.checked,
                "failed": self.failed, "failure_rate": self.failure_rate, "sample_rows": self.sample_rows}


def type_cast_passes(failed: int, checked: int) -> bool:
    return failed * 1000 <= checked


def date_ambiguous_passes(checked: int, failed: int) -> bool:
    return not (checked > 0 and failed == checked)


def decide(checks: Sequence[CheckResult], change_needs_person: bool) -> str:
    if any(c.check == "column_exists" and not c.passed for c in checks):
        return "rejected"
    if change_needs_person or any(not c.passed for c in checks):
        return "needs_review"
    return "approved"


def failing_data_checks(checks: Sequence[CheckResult]) -> list[CheckResult]:
    return [c for c in checks if c.check in DATA_CHECKS and not c.passed]

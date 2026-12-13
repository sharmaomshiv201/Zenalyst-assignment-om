"""SQL that reads raw rows through a table design. Checks and builds both use stage_sql(), so a value that
passes a check is a value the build loads.

Safety: school-supplied text (source names, empty values, tenant, dataset) only ever travels as a bind
parameter. The only text spliced into SQL is made by this module: aliases such as v3, numbers, the fixed
patterns from rules.py, and identifiers from quote_ident().
"""
from __future__ import annotations

from dataclasses import dataclass, field

from . import rules
from .rules import Column

# Pattern literals contain no quote or percent sign, so they are safe to splice into SQL text.
INT_RE = f"^{rules.INT_CORE}$"
DEC_RE = f"^{rules.DEC_CORE}$"
LEADING_ZERO_RE = f"^{rules.LEADING_ZERO_CORE}"


def quote_ident(name: str) -> str:
    """Quote an identifier. Used only for names we generate or take from the fixed meaning list."""
    return '"' + name.replace('"', '""') + '"'


@dataclass
class Sql:
    """A SQL string under construction, with its bind parameters kept in order."""
    parts: list[str] = field(default_factory=list)
    params: list = field(default_factory=list)

    def add(self, text: str, *params) -> "Sql":
        self.parts.append(text)
        self.params.extend(params)
        return self

    def extend(self, other: "Sql") -> "Sql":
        self.parts.extend(other.parts)
        self.params.extend(other.params)
        return self

    @property
    def text(self) -> str:
        return "".join(self.parts)


def _in_list(words) -> str:
    return ", ".join("'" + w + "'" for w in words)


def _pos(pos: tuple[int, int], t: str) -> str:
    return f"substr({t}, {pos[0]}, {pos[1]})"


def date_parts(fmt: str, t: str) -> tuple[str, str, str]:
    """SQL expressions (year, month, day) for a value t that already matches the format's pattern."""
    f = rules.DATE_FORMATS[fmt]
    year = f"{_pos(f.year, t)}::int"
    day = f"{_pos(f.day, t)}::int"
    month = f"ss_month_num({_pos(f.month, t)})" if f.month_is_name else f"{_pos(f.month, t)}::int"
    return year, month, day


def date_regex(fmt: str) -> str:
    return f"^{rules.DATE_FORMATS[fmt].core}$"


def cast_expr(col: Column, t: str, e: str) -> str:
    """Typed value of trimmed text t, or NULL when the value is empty (e) or does not convert."""
    if col.type == "text":
        return f"CASE WHEN NOT {e} THEN {t} END"
    if col.type == "integer":
        return (f"CASE WHEN NOT {e} AND {t} ~ '{INT_RE}' "
                f"AND length(ltrim(ltrim({t}, '+-'), '0')) <= {rules.MAX_INT_DIGITS} THEN {t}::bigint END")
    if col.type == "decimal":
        return f"CASE WHEN NOT {e} AND {t} ~ '{DEC_RE}' AND length({t}) <= {rules.MAX_DEC_LENGTH} THEN {t}::numeric END"
    if col.type == "boolean":
        return (f"CASE WHEN NOT {e} THEN CASE WHEN lower({t}) IN ({_in_list(rules.TRUE_WORDS)}) THEN true "
                f"WHEN lower({t}) IN ({_in_list(rules.FALSE_WORDS)}) THEN false END END")
    if col.type == "date":
        y, m, d = date_parts(col.format, t)
        return f"CASE WHEN NOT {e} AND {t} ~ '{date_regex(col.format)}' THEN ss_try_date({y}, {m}, {d}) END"
    raise ValueError(f"unknown type {col.type!r}")


def swapped_valid_expr(col: Column, t: str) -> str:
    """True when t is a value of the column's format that is also a real date with day and month swapped.
    Guarded by its own CASE: SQL does not promise to evaluate AND terms left to right, and casting the pieces of a
    value that does not match the format would raise."""
    y, m, d = date_parts(col.format, t)
    return (f"CASE WHEN {t} ~ '{date_regex(col.format)}' THEN ss_try_date({y}, {d}, {m}) IS NOT NULL "
            "ELSE false END")


def pg_type(col_type: str) -> str:
    return {"text": "text", "integer": "bigint", "decimal": "numeric", "date": "date", "boolean": "boolean"}[col_type]


def stage_sql(columns: list[Column], tenant: str, dataset: str) -> Sql:
    """One row per raw row (raw_id, source_file, source_row), with for each column i:
       r{i} raw text (NULL if missing), h{i} key present, t{i} trimmed text, e{i} empty, v{i} typed value.
    """
    l1 = Sql().add("SELECT id AS raw_id, source_file, source_row")
    for i, c in enumerate(columns):
        l1.add(f", row_data ->> %s AS r{i}, jsonb_exists(row_data, %s) AS h{i}, btrim(row_data ->> %s, %s) AS t{i}",
               c.source_name, c.source_name, c.source_name, rules.WS)
    l1.add(" FROM raw_records WHERE tenant_id = %s AND dataset = %s OFFSET 0", tenant, dataset)

    l2 = Sql().add("SELECT raw_id, source_file, source_row")
    for i, c in enumerate(columns):
        l2.add(f", r{i}, h{i}, t{i}, (t{i} IS NULL OR t{i} = '' OR t{i} = ANY(%s::text[])) AS e{i}",
               list(c.empty_values))
    l2.add(" FROM (").extend(l1).add(") a OFFSET 0")

    l3 = Sql().add("SELECT raw_id, source_file, source_row")
    for i, c in enumerate(columns):
        l3.add(f", r{i}, h{i}, t{i}, e{i}, {cast_expr(c, f't{i}', f'e{i}')} AS v{i}")
    l3.add(" FROM (").extend(l2).add(") b OFFSET 0")
    return l3       # OFFSET 0 on every layer stops Postgres from inlining a layer into its readers, so each value
                    # is trimmed, tested for emptiness and cast once per row instead of once per use.


def any_empty(indexes: list[int]) -> str:
    return "(" + " OR ".join(f"e{i}" for i in indexes) + ")"

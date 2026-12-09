"""Run the checks of a suggestion against the raw rows of a dataset.

Counts come from one aggregate query over all rows. A second, small query per failing check fetches up to ten
sample rows, lowest source_file, source_row first.
"""
from __future__ import annotations

import psycopg

from . import rules, sqlcast
from .rules import CheckResult, Column
from .sqlcast import Sql, any_empty

ORDER = 'ORDER BY source_file COLLATE "C", source_row, raw_id'


def dataset_has_rows(conn: psycopg.Connection, tenant: str, dataset: str) -> bool:
    row = conn.execute("SELECT 1 FROM raw_records WHERE tenant_id = %s AND dataset = %s LIMIT 1",
                       (tenant, dataset)).fetchone()
    return row is not None


def _samples(rows: list[dict]) -> list[dict]:
    return [{"source_file": r["source_file"], "source_row": r["source_row"]} for r in rows]


def run_checks(conn: psycopg.Connection, tenant: str, dataset: str, columns: list[Column]) -> list[CheckResult]:
    stage = sqlcast.stage_sql(columns, tenant, dataset)
    ids = [i for i, c in enumerate(columns) if c.part_of_id]

    agg = Sql().add("SELECT count(*) AS n")
    for i, c in enumerate(columns):
        agg.add(f", coalesce(bool_or(h{i}), false) AS h{i}")
        agg.add(f", count(*) FILTER (WHERE NOT e{i}) AS ne{i}, count(*) FILTER (WHERE e{i}) AS em{i}")
        if c.type != "text":
            agg.add(f", count(*) FILTER (WHERE NOT e{i} AND v{i} IS NULL) AS cf{i}")
        if c.type in ("integer", "decimal"):
            agg.add(f", count(*) FILTER (WHERE NOT e{i} AND t{i} ~ '{sqlcast.LEADING_ZERO_RE}') AS lz{i}")
        if c.type == "date" and rules.DATE_FORMATS[c.format].day_month_swappable:
            agg.add(f", count(*) FILTER (WHERE v{i} IS NOT NULL) AS dv{i}")
            agg.add(f", count(*) FILTER (WHERE v{i} IS NOT NULL AND {sqlcast.swapped_valid_expr(c, f't{i}')}) AS da{i}")
    if ids:
        empty = any_empty(ids)
        key = ", ".join(f"t{i}" for i in ids)
        agg.add(f", count(*) FILTER (WHERE {empty}) AS id_empty")
        agg.add(f", count(*) FILTER (WHERE NOT {empty}) AS id_full")
        agg.add(f", count(DISTINCT ROW({key})) FILTER (WHERE NOT {empty}) AS id_distinct")
    agg.add(" FROM (").extend(stage).add(") s")
    counts = conn.execute(agg.text, agg.params).fetchone()
    rows = counts["n"]

    def sample(where: str) -> list[dict]:
        q = Sql().add("SELECT source_file, source_row, raw_id FROM (").extend(stage).add(f") s WHERE {where} {ORDER} LIMIT %s",
                                                                                rules.SAMPLE_SIZE)
        return _samples(conn.execute(q.text, q.params).fetchall())

    def make(check: str, column: str | None, passed: bool, checked: int, failed: int, where: str | None) -> CheckResult:
        return CheckResult(check, column, passed, checked, failed, sample(where) if failed and where else [])

    out: list[CheckResult] = []
    for i, c in enumerate(columns):
        exists = counts[f"h{i}"]
        out.append(CheckResult("column_exists", c.source_name, exists, 1, 0 if exists else 1))
        if c.type != "text":
            failed, checked = counts[f"cf{i}"], counts[f"ne{i}"]
            out.append(make("type_cast", c.source_name, rules.type_cast_passes(failed, checked), checked, failed,
                            f"NOT e{i} AND v{i} IS NULL"))
        if c.type in ("integer", "decimal"):
            failed = counts[f"lz{i}"]
            out.append(make("leading_zeros", c.source_name, failed == 0, counts[f"ne{i}"], failed,
                            f"NOT e{i} AND t{i} ~ '{sqlcast.LEADING_ZERO_RE}'"))
        if c.type == "date" and rules.DATE_FORMATS[c.format].day_month_swappable:
            checked, failed = counts[f"dv{i}"], counts[f"da{i}"]
            out.append(make("date_ambiguous", c.source_name, rules.date_ambiguous_passes(checked, failed), checked,
                            failed, f"v{i} IS NOT NULL AND {sqlcast.swapped_valid_expr(c, f't{i}')}"))
        if not c.can_be_empty:
            failed = counts[f"em{i}"]
            out.append(make("not_empty", c.source_name, failed == 0, rows, failed, f"e{i}"))

    out.append(CheckResult("id_present", None, bool(ids), 1, 0 if ids else 1))
    if ids:
        empty = any_empty(ids)
        failed = counts["id_empty"]
        out.append(make("id_not_empty", None, failed == 0, rows, failed, empty))
        dup_failed = counts["id_full"] - counts["id_distinct"]
        result = CheckResult("id_unique", None, dup_failed == 0, counts["id_full"], dup_failed)
        if dup_failed:
            part = ", ".join(f"t{i}" for i in ids)
            q = Sql().add("SELECT source_file, source_row FROM (SELECT raw_id, source_file, source_row, row_number() OVER "
                          f"(PARTITION BY {part} ORDER BY source_file COLLATE \"C\", source_row, raw_id) AS rn FROM (")
            q.extend(stage).add(f") s WHERE NOT {empty}) d WHERE rn > 1 {ORDER} LIMIT %s", rules.SAMPLE_SIZE)
            result.sample_rows = _samples(conn.execute(q.text, q.params).fetchall())
        out.append(result)
    return out

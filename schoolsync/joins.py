"""Can two clean tables be joined safely? Decided from the data, never from column names."""
from __future__ import annotations

import psycopg
from psycopg import errors as pg_errors

from . import builds, service
from .problems import ProblemError
from .rules import Column
from .sqlcast import quote_ident

SAFE_MATCH_RATE = 0.95


def _side(conn: psycopg.Connection, tenant: str, dataset: str, meaning: str, version: int | None):
    """(column, clean table) for one side. Order of problems: 404, then 422 for the column, then 409 not built."""
    if version is not None:
        if not service.dataset_exists(conn, tenant, dataset):
            from .problems import not_found
            raise not_found("dataset")
        vrow = service.get_version_row(conn, tenant, dataset, version)
        column = _column(vrow, dataset, meaning)
        build = builds.completed_build(conn, vrow["id"])
        if not build:
            raise ProblemError(409, "not_built", "Not built", f"Version {version} of {dataset!r} has no completed build.")
    else:
        vrow, build = builds.resolve(conn, tenant, dataset, None)
        column = _column(vrow, dataset, meaning)
    return column, build["clean_table"]


def _column(vrow: dict, dataset: str, meaning: str) -> Column:
    for c in vrow["columns"]:
        if c["meaning"] == meaning:
            return Column.from_dict(c)
    raise ProblemError(422, "unknown_column", "Unknown column",
                       f"Version {vrow['version']} of {dataset!r} has no column with meaning {meaning!r}.")


def check_join(conn: psycopg.Connection, tenant: str, left: dict, right: dict) -> dict:
    for attempt in (1, 2):                      # a build may retire a table between lookup and read
        lcol, ltable = _side(conn, tenant, left["dataset"], left["column"], left.get("version"))
        rcol, rtable = _side(conn, tenant, right["dataset"], right["column"], right.get("version"))
        if lcol.type != rcol.type:
            raise ProblemError(422, "type_mismatch", "Types differ",
                               f"{left['column']!r} is {lcol.type} on the left and {rcol.type} on the right.")
        lt, rt = quote_ident(ltable), quote_ident(rtable)
        lc, rc = quote_ident(lcol.meaning), quote_ident(rcol.meaning)
        try:
            row = conn.execute(f"""
                WITH lv AS (SELECT {lc} AS v FROM {lt} WHERE {lc} IS NOT NULL),
                     lg AS (SELECT v, count(*) AS c FROM lv GROUP BY v),
                     rg AS (SELECT {rc} AS v, count(*) AS c FROM {rt} WHERE {rc} IS NOT NULL GROUP BY {rc})
                SELECT (SELECT count(*) FROM {lt}) AS left_rows,
                       (SELECT count(*) FROM {rt}) AS right_rows,
                       (SELECT count(*) FROM lv) AS left_filled,
                       NOT EXISTS (SELECT 1 FROM lg WHERE c > 1) AS left_unique,
                       NOT EXISTS (SELECT 1 FROM rg WHERE c > 1) AS right_unique,
                       (SELECT coalesce(sum(lg.c), 0) FROM lg JOIN rg USING (v)) AS matched,
                       EXISTS (SELECT 1 FROM lg JOIN rg USING (v) WHERE rg.c > 1) AS double_counts
            """).fetchone()
            break
        except pg_errors.UndefinedTable:
            conn.rollback()
            if attempt == 2:
                raise
    rate = float(row["matched"]) / row["left_filled"] if row["left_filled"] else 0.0
    left_unique, right_unique = row["left_unique"], row["right_unique"]
    kind = {(True, True): "one_to_one", (True, False): "one_to_many",
            (False, True): "many_to_one", (False, False): "many_to_many"}[(left_unique, right_unique)]
    return {"left_rows": row["left_rows"], "right_rows": row["right_rows"], "left_unique": left_unique,
            "right_unique": right_unique, "match_rate": rate, "kind": kind, "double_counts": row["double_counts"],
            "decision": "safe" if not row["double_counts"] and rate >= SAFE_MATCH_RATE else "unsafe"}

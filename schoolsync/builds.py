"""Builds: turn raw rows into a typed clean table using one saved version, and read the result.

A build is one transaction made of a few set-based statements (CREATE TABLE AS, INSERT ... SELECT). It writes
into a new table named after the job, then points the version at that table in a single statement. Readers
therefore see either the previous complete build or the new one, never a half-built table. The previous
table is dropped after the swap has committed.
"""
from __future__ import annotations

import base64
import binascii
import json
import logging
import threading
import uuid
from datetime import date
from decimal import Decimal

import psycopg
from psycopg import errors as pg_errors

from . import service, sqlcast
from .db import advisory_lock
from .problems import ProblemError, not_found
from .rules import Column
from .sqlcast import Sql, quote_ident

log = logging.getLogger("schoolsync.builds")
MAX_PAGE = 1000


# ------------------------------------------------------------------------------------------ requests

def enqueue_build(conn: psycopg.Connection, tenant: str, dataset: str, version: int) -> str:
    if not service.dataset_exists(conn, tenant, dataset):
        raise not_found("dataset")
    vrow = service.get_version_row(conn, tenant, dataset, version)
    row = conn.execute(
        "INSERT INTO build_jobs (tenant_id, dataset, version_id, version, status) VALUES (%s, %s, %s, %s, 'queued') "
        "RETURNING job_id", (tenant, dataset, vrow["id"], version)).fetchone()
    return str(row["job_id"])


def get_job(conn: psycopg.Connection, tenant: str, job_id: str) -> dict:
    try:
        key = uuid.UUID(job_id)
    except ValueError:
        raise not_found("job") from None
    row = conn.execute("SELECT * FROM build_jobs WHERE job_id = %s AND tenant_id = %s", (key, tenant)).fetchone()
    if row is None:
        raise not_found("job")
    return {"job_id": str(row["job_id"]), "dataset": row["dataset"], "version": row["version"],
            "status": row["status"], "rows_received": row["rows_received"], "rows_loaded": row["rows_loaded"],
            "rows_rejected": row["rows_rejected"], "error": row["error"]}


# ------------------------------------------------------------------------------------------ the build

def run_build(conn: psycopg.Connection, job: dict) -> dict:
    """Run one build inside the caller's transaction. Returns the row counts."""
    advisory_lock(conn, "build", str(job["version_id"]))
    vrow = conn.execute("SELECT columns FROM dataset_versions WHERE id = %s", (job["version_id"],)).fetchone()
    cols = [Column.from_dict(c) for c in vrow["columns"]]
    seq = job["seq"]
    table = f"clean_{seq}"

    stage = sqlcast.stage_sql(cols, job["tenant_id"], job["dataset"])
    flags = Sql().add("SELECT raw_id, source_file, source_row")
    for i, c in enumerate(cols):
        must_fill = (not c.can_be_empty) or c.part_of_id
        flags.add(f", r{i}, t{i}, v{i}, (NOT e{i} AND v{i} IS NULL) AS cc{i}, "
                  f"{'e' + str(i) if must_fill else 'false'} AS en{i}")
    flags.add(" FROM (").extend(stage).add(") s")
    bad = " OR ".join(f"cc{i} OR en{i}" for i in range(len(cols)))
    names_in = ", ".join(f"r{i}, t{i}, v{i}, cc{i}, en{i}" for i in range(len(cols)))
    conn.execute(f"CREATE TEMP TABLE build_stage ON COMMIT DROP AS SELECT raw_id, source_file, source_row, {names_in}, "
                 f"({bad}) AS bad FROM (" + flags.text + ") f", flags.params)

    # 1. Every value that cannot be loaded, with its reason.
    rej = Sql().add("INSERT INTO rejected_values (job_seq, raw_id, source_file, source_row, column_key, column_name, "
                    "value, reason) ")
    branches = []
    for i, c in enumerate(cols):
        for flag, reason in ((f"cc{i}", "cannot_convert"), (f"en{i}", "empty_not_allowed")):
            if reason == "empty_not_allowed" and not ((not c.can_be_empty) or c.part_of_id):
                continue
            branches.append(Sql().add(
                "SELECT %s::bigint, raw_id, source_file, source_row, %s::text, %s::text, r" + str(i) +
                f", '{reason}' FROM build_stage WHERE {flag}", seq, c.source_name, c.source_name))
    id_idx = [i for i, c in enumerate(cols) if c.part_of_id]
    id_text = ", ".join(f"t{i}" for i in id_idx)
    if id_idx:
        branches.append(Sql().add(
            "SELECT %s::bigint, raw_id, source_file, source_row, ''::text, NULL::text, "
            f"concat_ws(' | ', {id_text}), 'duplicate_id' FROM (SELECT *, row_number() OVER (PARTITION BY {id_text} "
            "ORDER BY source_file COLLATE \"C\", source_row, raw_id) AS rn FROM build_stage WHERE NOT bad) d "
            "WHERE rn > 1", seq))
    for n, b in enumerate(branches):
        rej.add(" UNION ALL " if n else "").extend(b)
    conn.execute(rej.text, rej.params)

    # 2. The clean table: typed columns named by meaning, loaded from every row that is not rejected.
    names = [quote_ident(c.meaning) for c in cols]
    ddl = ", ".join(f"{n} {sqlcast.pg_type(c.type)}" for n, c in zip(names, cols))
    conn.execute(f'CREATE TABLE {quote_ident(table)} (raw_id bigint NOT NULL, source_file text COLLATE "C" NOT NULL, '
                 f"source_row integer NOT NULL, {ddl}, PRIMARY KEY (source_file, source_row, raw_id))")
    values = ", ".join(f"s.v{i}" for i in range(len(cols)))
    conn.execute(
        f"INSERT INTO {quote_ident(table)} (raw_id, source_file, source_row, {', '.join(names)}) "
        f"SELECT s.raw_id, s.source_file, s.source_row, {values} FROM build_stage s "
        "WHERE NOT s.bad AND NOT EXISTS (SELECT 1 FROM rejected_values r WHERE r.job_seq = %s AND r.raw_id = s.raw_id "
        "AND r.reason = 'duplicate_id') "
        'ORDER BY s.source_file COLLATE "C", s.source_row, s.raw_id', (seq,))

    counts = conn.execute(
        "SELECT (SELECT count(*) FROM build_stage) AS received, "
        f"(SELECT count(*) FROM {quote_ident(table)}) AS loaded").fetchone()
    received, loaded = counts["received"], counts["loaded"]

    # 3. Swap readers to the new table in one statement, then retire the previous build.
    previous = conn.execute("SELECT job_seq FROM version_builds WHERE version_id = %s FOR UPDATE",
                            (job["version_id"],)).fetchone()
    conn.execute("INSERT INTO version_builds (version_id, job_seq) VALUES (%s, %s) "
                 "ON CONFLICT (version_id) DO UPDATE SET job_seq = EXCLUDED.job_seq", (job["version_id"], seq))
    from .activation import refresh_live_view          # imported here: activation imports this module
    refresh_live_view(conn, job["version_id"], table)
    old_table = None
    if previous:
        old_table = f"clean_{previous['job_seq']}"
        conn.execute("UPDATE build_jobs SET clean_table = NULL WHERE seq = %s", (previous["job_seq"],))
        conn.execute("DELETE FROM rejected_values WHERE job_seq = %s", (previous["job_seq"],))
    conn.execute("UPDATE build_jobs SET status = 'succeeded', rows_received = %s, rows_loaded = %s, "
                 "rows_rejected = %s, clean_table = %s, finished_at = now() WHERE seq = %s",
                 (received, loaded, received - loaded, table, seq))
    return {"received": received, "loaded": loaded, "rejected": received - loaded, "old_table": old_table}


# ------------------------------------------------------------------------------------------ the worker

class BuildWorker:
    """Runs queued builds on background threads. The queue is the build_jobs table, so a restart loses nothing:
    jobs that were running when the process stopped are queued again."""

    def __init__(self, pool, threads: int = 2):
        self.pool, self.n = pool, threads
        self._wake = threading.Event()
        self._stop = threading.Event()
        self._threads: list[threading.Thread] = []

    def start(self) -> None:
        with self.pool.connection() as conn:
            conn.execute("UPDATE build_jobs SET status = 'queued', started_at = NULL WHERE status = 'running'")
            sweep_orphan_tables(conn)
        for i in range(self.n):
            t = threading.Thread(target=self._loop, name=f"build-worker-{i}", daemon=True)
            t.start()
            self._threads.append(t)

    def stop(self) -> None:
        self._stop.set()
        self._wake.set()
        for t in self._threads:
            t.join(timeout=5)

    def notify(self) -> None:
        self._wake.set()

    def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                job = self._claim()
            except Exception:
                log.exception("could not claim a build job")
                self._stop.wait(2)
                continue
            if job is None:
                self._wake.wait(1.0)
                self._wake.clear()
                continue
            self._run(job)

    def _claim(self) -> dict | None:
        with self.pool.connection() as conn:
            return conn.execute(
                "UPDATE build_jobs SET status = 'running', started_at = now() WHERE seq = ("
                " SELECT seq FROM build_jobs WHERE status = 'queued' ORDER BY seq FOR UPDATE SKIP LOCKED LIMIT 1) "
                "RETURNING seq, tenant_id, dataset, version_id, version").fetchone()

    def _run(self, job: dict) -> None:
        extra = {"fields": {"job_seq": job["seq"], "dataset": job["dataset"], "version": job["version"]}}
        try:
            with self.pool.connection() as conn:
                summary = run_build(conn, job)
            drop_table(self.pool, summary["old_table"])
            log.info("build finished", extra={"fields": {**extra["fields"], **{k: v for k, v in summary.items()
                                                                                if k != "old_table"}}})
        except Exception as exc:
            log.exception("build failed", extra=extra)
            message = f"The build failed ({type(exc).__name__}). See the service log for job {job['seq']}."
            with self.pool.connection() as conn:
                conn.execute("UPDATE build_jobs SET status = 'failed', error = %s, finished_at = now() WHERE seq = %s",
                             (message, job["seq"]))


def drop_table_on(conn: psycopg.Connection, table: str | None) -> None:
    if table:
        conn.execute(f"DROP TABLE IF EXISTS {quote_ident(table)}")


def drop_table(pool, table: str | None) -> None:
    if table:
        with pool.connection() as conn:
            conn.execute(f"DROP TABLE IF EXISTS {quote_ident(table)}")


def sweep_orphan_tables(conn: psycopg.Connection) -> None:
    """Drop clean tables that no current build points at (a crash between the swap and the drop leaves one)."""
    live = {f"clean_{r['job_seq']}" for r in conn.execute("SELECT job_seq FROM version_builds").fetchall()}
    live |= {f"clean_{r['seq']}" for r in conn.execute(
        "SELECT seq FROM build_jobs WHERE status IN ('queued', 'running')").fetchall()}
    for r in conn.execute("SELECT tablename FROM pg_tables WHERE schemaname = current_schema() "
                          "AND tablename ~ '^clean_[0-9]+$'").fetchall():
        if r["tablename"] not in live:
            conn.execute(f"DROP TABLE IF EXISTS {quote_ident(r['tablename'])}")


# ------------------------------------------------------------------------------------------ reading

def completed_build(conn: psycopg.Connection, version_id: int) -> dict | None:
    return conn.execute(
        "SELECT j.seq, j.clean_table, j.rows_received, j.rows_loaded, j.rows_rejected FROM version_builds vb "
        "JOIN build_jobs j ON j.seq = vb.job_seq WHERE vb.version_id = %s AND j.status = 'succeeded'",
        (version_id,)).fetchone()


def _default_candidates(conn: psycopg.Connection, tenant: str, dataset: str):
    """Versions a reader without a version may see, best first: the active one, then the newest."""
    active = conn.execute(
        "SELECT v.id, v.version, v.change_type, v.columns FROM active_versions a "
        "JOIN dataset_versions v ON v.id = a.version_id WHERE a.tenant_id = %s AND a.dataset = %s",
        (tenant, dataset)).fetchone()
    if active:
        yield active
    yield from conn.execute("SELECT id, version, change_type, columns FROM dataset_versions "
                            "WHERE tenant_id = %s AND dataset = %s ORDER BY version DESC", (tenant, dataset))


def resolve(conn: psycopg.Connection, tenant: str, dataset: str, version: int | None) -> tuple[dict, dict]:
    """The version a reader means and its complete build. 404 when there is no such dataset or version, 409 when
    the version has never finished building."""
    if not service.dataset_exists(conn, tenant, dataset):
        raise not_found("dataset")
    if version is not None:
        vrow = service.get_version_row(conn, tenant, dataset, version)
        build = completed_build(conn, vrow["id"])
        if build:
            return vrow, build
        raise ProblemError(409, "not_built", "Not built", f"Version {version} of {dataset!r} has no completed build.")
    for cand in _default_candidates(conn, tenant, dataset):
        build = completed_build(conn, cand["id"])
        if build:
            return cand, build
    raise ProblemError(409, "not_built", "Not built", f"{dataset!r} has no completed build yet.")


def encode_cursor(parts: list) -> str:
    return base64.urlsafe_b64encode(json.dumps(parts).encode()).decode().rstrip("=")


def decode_cursor(cursor: str | None, size: int) -> list | None:
    if not cursor:
        return None
    try:
        parts = json.loads(base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4)))
        if isinstance(parts, list) and len(parts) == size:
            return parts
    except (ValueError, binascii.Error):
        pass
    raise ProblemError(422, "invalid_cursor", "Invalid cursor", "The cursor is not valid. Use next_cursor as given.")


def _json_value(v):
    if isinstance(v, Decimal):
        return float(v)
    if isinstance(v, date):
        return v.isoformat()
    return v


def page_rows(conn: psycopg.Connection, tenant: str, dataset: str, version: int | None, limit: int,
              cursor: str | None) -> dict:
    last = decode_cursor(cursor, 3)
    for attempt in (1, 2):                      # a build may retire the table between lookup and read: look up again
        vrow, build = resolve(conn, tenant, dataset, version)
        cols = [Column.from_dict(c) for c in vrow["columns"]]
        names = [quote_ident(c.meaning) for c in cols]
        where, params = "", []
        if last:
            where = "WHERE (source_file, source_row, raw_id) > (%s::text, %s::int, %s::bigint)"
            params = list(last)
        try:
            rows = conn.execute(
                f"SELECT raw_id, source_file, source_row, {', '.join(names)} FROM {quote_ident(build['clean_table'])} "
                f"{where} ORDER BY source_file, source_row, raw_id LIMIT %s", params + [limit + 1]).fetchall()
            break
        except pg_errors.UndefinedTable:
            conn.rollback()
            if attempt == 2:
                raise
    more = len(rows) > limit
    rows = rows[:limit]
    out = []
    for r in rows:
        item = {"source_file": r["source_file"], "source_row": r["source_row"]}
        for c in cols:
            item[c.meaning] = _json_value(r[c.meaning])
        out.append(item)
    nxt = encode_cursor([rows[-1]["source_file"], rows[-1]["source_row"], rows[-1]["raw_id"]]) if more else None
    return {"dataset": dataset, "version": vrow["version"], "rows": out, "next_cursor": nxt}


def page_rejected(conn: psycopg.Connection, tenant: str, dataset: str, version: int, limit: int,
                  cursor: str | None) -> dict:
    last = decode_cursor(cursor, 4)
    vrow, build = resolve(conn, tenant, dataset, version)
    where, params = "", [build["seq"]]
    if last:
        where = "AND (source_file, source_row, column_key, raw_id) > (%s::text, %s::int, %s::text, %s::bigint)"
        params += list(last)
    rows = conn.execute(
        "SELECT source_file, source_row, column_key, column_name, value, reason, raw_id FROM rejected_values "
        f"WHERE job_seq = %s {where} ORDER BY source_file, source_row, column_key, raw_id LIMIT %s",
        params + [limit + 1]).fetchall()
    more = len(rows) > limit
    rows = rows[:limit]
    items = [{"source_file": r["source_file"], "source_row": r["source_row"], "column": r["column_name"],
              "value": r["value"], "reason": r["reason"]} for r in rows]
    nxt = encode_cursor([rows[-1]["source_file"], rows[-1]["source_row"], rows[-1]["column_key"],
                         rows[-1]["raw_id"]]) if more else None
    return {"dataset": dataset, "version": vrow["version"], "items": items, "next_cursor": nxt}

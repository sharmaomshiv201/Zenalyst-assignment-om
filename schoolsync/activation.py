"""Bonus: switch the version readers see without downtime, and switch back.

Activation builds the version if it has no build yet (readers keep seeing the old version meanwhile), checks that
nothing is lost, then swaps a view in one transaction. Rollback is the same swap in the other direction.
"""
from __future__ import annotations

import psycopg

from . import builds, service
from .db import advisory_lock
from .problems import ProblemError, not_found
from .rules import Column
from .sqlcast import quote_ident

NUMERIC = ("integer", "decimal")


def active_row(conn: psycopg.Connection, tenant: str, dataset: str) -> dict | None:
    return conn.execute(
        "SELECT a.id, a.version_id, a.previous_version_id, v.version FROM active_versions a "
        "JOIN dataset_versions v ON v.id = a.version_id WHERE a.tenant_id = %s AND a.dataset = %s",
        (tenant, dataset)).fetchone()


def set_live_view(conn: psycopg.Connection, active_id: int, vrow: dict, clean_table: str) -> None:
    """(Re)create live_<id> over a version's clean table. DDL is transactional, so readers see old or new, never neither."""
    cols = [Column.from_dict(c) for c in vrow["columns"]]
    names = ", ".join(quote_ident(c.meaning) for c in cols)
    view = quote_ident(f"live_{active_id}")
    conn.execute(f"DROP VIEW IF EXISTS {view}")
    conn.execute(f"CREATE VIEW {view} AS SELECT raw_id, source_file, source_row, {names} "
                 f"FROM {quote_ident(clean_table)}")


def refresh_live_view(conn: psycopg.Connection, version_id: int, clean_table: str) -> None:
    """Called when a build replaces the table of the active version, so the view never points at a retired table."""
    row = conn.execute("SELECT a.id, v.columns FROM active_versions a JOIN dataset_versions v ON v.id = a.version_id "
                       "WHERE a.version_id = %s", (version_id,)).fetchone()
    if row:
        set_live_view(conn, row["id"], row, clean_table)


def _ensure_built(conn: psycopg.Connection, tenant: str, dataset: str, vrow: dict) -> dict:
    build = builds.completed_build(conn, vrow["id"])
    if build:
        return build
    job = conn.execute(
        "INSERT INTO build_jobs (tenant_id, dataset, version_id, version, status, started_at) "
        "VALUES (%s, %s, %s, %s, 'running', now()) RETURNING seq, tenant_id, dataset, version_id, version",
        (tenant, dataset, vrow["id"], vrow["version"])).fetchone()
    conn.commit()                                  # the job row is visible, and the build runs in its own transaction
    try:
        summary = builds.run_build(conn, job)
        conn.commit()
    except Exception:
        conn.rollback()
        conn.execute("UPDATE build_jobs SET status = 'failed', error = 'The build failed during activation.', "
                     "finished_at = now() WHERE seq = %s", (job["seq"],))
        conn.commit()
        raise
    builds.drop_table_on(conn, summary["old_table"])
    conn.commit()
    return builds.completed_build(conn, vrow["id"])


def _refuse_if_lossy(conn: psycopg.Connection, old: dict, old_build: dict, new_v: dict, new_build: dict) -> None:
    """A switch may not lose a row the active version loaded, nor change a total over the rows both loaded."""
    ot, nt = quote_ident(old_build["clean_table"]), quote_ident(new_build["clean_table"])
    lost = conn.execute(f"SELECT count(*) AS n FROM {ot} o WHERE NOT EXISTS "
                        f"(SELECT 1 FROM {nt} n WHERE n.raw_id = o.raw_id)").fetchone()["n"]
    if lost:
        raise ProblemError(409, "activation_refused", "Activation refused",
                           f"Version {new_v['version']} rejects {lost} row(s) that version {old['version']} loads.")
    old_cols = {c["meaning"]: c for c in old["columns"]}
    for c in new_v["columns"]:
        o = old_cols.get(c["meaning"])
        if o and o["type"] in NUMERIC and c["type"] in NUMERIC:
            m = quote_ident(c["meaning"])
            row = conn.execute(f"SELECT sum(o.{m})::numeric AS a, sum(n.{m})::numeric AS b FROM {ot} o "
                               f"JOIN {nt} n ON n.raw_id = o.raw_id").fetchone()
            if row["a"] != row["b"]:
                raise ProblemError(409, "activation_refused", "Activation refused",
                                   f"The total of {c['meaning']!r} would change from {row['a']} to {row['b']}.")


def activate(conn: psycopg.Connection, tenant: str, dataset: str, version: int) -> dict:
    if not service.dataset_exists(conn, tenant, dataset):
        raise not_found("dataset")
    vrow = service.get_version_row(conn, tenant, dataset, version)
    current = active_row(conn, tenant, dataset)
    if current and current["version_id"] == vrow["id"]:
        return {"dataset": dataset, "active_version": version}
    build = _ensure_built(conn, tenant, dataset, vrow)               # may take a while; readers are not affected
    advisory_lock(conn, "activate", tenant, dataset)
    current = active_row(conn, tenant, dataset)
    if current and current["version_id"] == vrow["id"]:
        return {"dataset": dataset, "active_version": version}
    if current:
        old_v = conn.execute("SELECT version, columns FROM dataset_versions WHERE id = %s",
                             (current["version_id"],)).fetchone()
        old_build = builds.completed_build(conn, current["version_id"])
        _refuse_if_lossy(conn, old_v, old_build, vrow, build)
    row = conn.execute(
        "INSERT INTO active_versions (tenant_id, dataset, version_id, previous_version_id) VALUES (%s, %s, %s, %s) "
        "ON CONFLICT (tenant_id, dataset) DO UPDATE SET version_id = EXCLUDED.version_id, "
        "previous_version_id = EXCLUDED.previous_version_id, activated_at = now() RETURNING id",
        (tenant, dataset, vrow["id"], current["version_id"] if current else None)).fetchone()
    set_live_view(conn, row["id"], vrow, build["clean_table"])
    return {"dataset": dataset, "active_version": version}


def rollback(conn: psycopg.Connection, tenant: str, dataset: str, version: int) -> dict:
    if not service.dataset_exists(conn, tenant, dataset):
        raise not_found("dataset")
    vrow = service.get_version_row(conn, tenant, dataset, version)
    advisory_lock(conn, "activate", tenant, dataset)
    current = active_row(conn, tenant, dataset)
    if not current or current["version_id"] != vrow["id"]:
        raise ProblemError(409, "not_active", "Not active", f"Version {version} is not the active version.")
    if current["previous_version_id"] is None:
        raise ProblemError(409, "nothing_to_roll_back_to", "Nothing to roll back to",
                           "No version was active before this one.")
    prev = conn.execute("SELECT id, version, columns FROM dataset_versions WHERE id = %s",
                        (current["previous_version_id"],)).fetchone()
    build = builds.completed_build(conn, prev["id"])
    if not build:
        raise ProblemError(409, "not_built", "Not built", f"Version {prev['version']} has no completed build.")
    conn.execute("UPDATE active_versions SET version_id = %s, previous_version_id = NULL, activated_at = now() "
                 "WHERE id = %s", (prev["id"], current["id"]))
    set_live_view(conn, current["id"], prev, build["clean_table"])
    return {"dataset": dataset, "active_version": prev["version"]}

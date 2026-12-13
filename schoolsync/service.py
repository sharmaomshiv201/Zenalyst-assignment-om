"""Suggestions and versions: check a suggestion, decide, and save approved designs as versions."""
from __future__ import annotations

import uuid
from dataclasses import replace

import psycopg
from psycopg.types.json import Jsonb

from . import checks as checks_mod
from . import rules
from .db import advisory_lock
from .problems import ProblemError, not_found
from .rules import CheckResult, Column


# ------------------------------------------------------------------------------------------ versions

def latest_version(conn: psycopg.Connection, tenant: str, dataset: str) -> dict | None:
    return conn.execute(
        "SELECT id, version, change_type, columns, created_at FROM dataset_versions "
        "WHERE tenant_id = %s AND dataset = %s ORDER BY version DESC LIMIT 1", (tenant, dataset)).fetchone()


def columns_of(row: dict | None) -> list[Column] | None:
    return None if row is None else [Column.from_dict(c) for c in row["columns"]]


def save_version(conn: psycopg.Connection, tenant: str, dataset: str, columns: list[Column],
                 change: rules.Change, latest: dict | None) -> int:
    number = 1 if latest is None else latest["version"] + 1
    conn.execute(
        "INSERT INTO dataset_versions (tenant_id, dataset, version, change_type, columns) VALUES (%s, %s, %s, %s, %s)",
        (tenant, dataset, number, change.change_type, Jsonb([c.to_dict() for c in columns])))
    return number


# ------------------------------------------------------------------------------------------ suggestions

def result_body(suggestion_id, dataset: str, decision: str, version: int | None, change_type: str | None,
                checks: list[dict]) -> dict:
    return {"suggestion_id": str(suggestion_id), "dataset": dataset, "decision": decision, "version": version,
            "change_type": change_type, "checks": checks}


def evaluate(conn: psycopg.Connection, tenant: str, dataset: str,
             columns: list[Column]) -> tuple[list[CheckResult], str, rules.Change]:
    """Run the checks and compare with the latest version. Returns (checks, decision, change)."""
    results = checks_mod.run_checks(conn, tenant, dataset, columns)
    change = rules.classify_change(columns_of(latest_version(conn, tenant, dataset)), columns)
    return results, rules.decide(results, change.needs_person), change


def create_suggestion(conn: psycopg.Connection, tenant: str, dataset: str, columns: list[Column]) -> dict:
    if not checks_mod.dataset_has_rows(conn, tenant, dataset):
        raise not_found("dataset")
    results, decision, change = evaluate(conn, tenant, dataset, columns)
    version = None
    if decision == "approved":
        version, change, decision = _save_under_lock(conn, tenant, dataset, columns, accept_person_changes=False)
    checks = [c.to_dict() for c in results]
    row = conn.execute(
        "INSERT INTO suggestions (tenant_id, dataset, columns, decision, version, change_type, checks) "
        "VALUES (%s, %s, %s, %s, %s, %s, %s) RETURNING id",
        (tenant, dataset, Jsonb([c.to_dict() for c in columns]), decision, version, change.change_type,
         Jsonb(checks))).fetchone()
    return result_body(row["id"], dataset, decision, version, change.change_type, checks)


def _save_under_lock(conn, tenant, dataset, columns, accept_person_changes: bool):
    """Save a design as the next version unless it equals the latest. Re-reads the latest under a lock, so two
    requests that arrive together cannot both write the same version number. Returns (version, change, decision)."""
    advisory_lock(conn, "versions", tenant, dataset)
    latest = latest_version(conn, tenant, dataset)
    change = rules.classify_change(columns_of(latest), columns)
    if change.change_type is None:                                    # identical to the latest version
        return latest["version"], change, "approved"
    if change.needs_person and not accept_person_changes:
        return None, change, "needs_review"
    return save_version(conn, tenant, dataset, columns, change, latest), change, "approved"


def get_suggestion(conn: psycopg.Connection, tenant: str, suggestion_id: str) -> dict:
    try:
        key = uuid.UUID(suggestion_id)
    except ValueError:
        raise not_found("suggestion") from None
    row = conn.execute("SELECT * FROM suggestions WHERE id = %s AND tenant_id = %s", (key, tenant)).fetchone()
    if row is None:
        raise not_found("suggestion")
    return row


def present(row: dict) -> dict:
    return result_body(row["id"], row["dataset"], row["decision"], row["version"], row["change_type"], row["checks"])


def merge_overrides(columns: list[Column], overrides: list[dict]) -> list[Column]:
    by_name = {c.source_name: c for c in columns}
    for o in overrides:
        name = o["source_name"]
        if name not in by_name:
            raise ProblemError(422, "invalid_approval", "Invalid approval",
                               f"The suggestion has no column named {name!r}.")
        changes = {k: v for k, v in o.items() if k != "source_name" and v is not None}
        if "empty_values" in changes:
            changes["empty_values"] = tuple(changes["empty_values"])
        by_name[name] = replace(by_name[name], **changes)
    return [by_name[c.source_name] for c in columns]


def approve(conn: psycopg.Connection, tenant: str, suggestion_id: str, approved_by: str | None,
            overrides: list[dict]) -> dict:
    row = get_suggestion(conn, tenant, suggestion_id)
    advisory_lock(conn, "suggestion", str(row["id"]))
    row = get_suggestion(conn, tenant, suggestion_id)                  # re-read: another approval may have won
    if row["decision"] == "approved":
        raise ProblemError(409, "already_approved", "Already approved", "This suggestion is already approved.")
    dataset = row["dataset"]
    columns = merge_overrides([Column.from_dict(c) for c in row["columns"]], overrides)
    validate_design(columns)
    results, decision, change = evaluate(conn, tenant, dataset, columns)
    failing = rules.failing_data_checks(results)
    if failing:
        body = result_body(row["id"], dataset, decision, None, change.change_type, [c.to_dict() for c in results])
        raise ProblemError(409, "checks_failed", "Checks still fail",
                           "A data check still fails after your changes, so nothing was saved: " +
                           ", ".join(sorted({c.check for c in failing})) + ".", result=body)
    version, change, _ = _save_under_lock(conn, tenant, dataset, columns, accept_person_changes=True)
    checks = [c.to_dict() for c in results]
    conn.execute("UPDATE suggestions SET decision = 'approved', version = %s, change_type = %s, columns = %s, "
                 "checks = %s, approved_by = %s, updated_at = now() WHERE id = %s",
                 (version, change.change_type, Jsonb([c.to_dict() for c in columns]), Jsonb(checks), approved_by,
                  row["id"]))
    return result_body(row["id"], dataset, "approved", version, change.change_type, checks)


def validate_design(columns: list[Column]) -> None:
    """Rules the schema cannot express; shared by suggestions and approvals."""
    names, meanings = set(), set()
    for c in columns:
        if c.type == "date" and c.format not in rules.DATE_FORMATS:
            raise ProblemError(422, "invalid_suggestion", "Invalid suggestion",
                               f"Column {c.source_name!r} is a date and needs a format, one of: "
                               + ", ".join(rules.DATE_FORMATS) + ".")
        if c.source_name in names or c.meaning in meanings:
            raise ProblemError(422, "invalid_suggestion", "Invalid suggestion",
                               "Two columns share a source_name or a meaning.")
        names.add(c.source_name)
        meanings.add(c.meaning)


# ------------------------------------------------------------------------------------------ reading versions

def dataset_exists(conn: psycopg.Connection, tenant: str, dataset: str) -> bool:
    return checks_mod.dataset_has_rows(conn, tenant, dataset)


def list_versions(conn: psycopg.Connection, tenant: str, dataset: str) -> dict:
    if not dataset_exists(conn, tenant, dataset):
        raise not_found("dataset")
    rows = conn.execute("SELECT version, change_type, created_at FROM dataset_versions "
                        "WHERE tenant_id = %s AND dataset = %s ORDER BY version", (tenant, dataset)).fetchall()
    return {"dataset": dataset, "versions": [
        {"version": r["version"], "change_type": r["change_type"], "created_at": r["created_at"].isoformat()}
        for r in rows]}


def get_version_row(conn: psycopg.Connection, tenant: str, dataset: str, version: int) -> dict:
    row = conn.execute("SELECT id, version, change_type, columns, created_at FROM dataset_versions "
                       "WHERE tenant_id = %s AND dataset = %s AND version = %s", (tenant, dataset, version)).fetchone()
    if row is None:
        raise not_found("version")
    return row


def version_detail(conn: psycopg.Connection, tenant: str, dataset: str, version: int) -> dict:
    row = get_version_row(conn, tenant, dataset, version)
    return {"dataset": dataset, "version": row["version"], "change_type": row["change_type"],
            "columns": row["columns"], "created_at": row["created_at"].isoformat()}

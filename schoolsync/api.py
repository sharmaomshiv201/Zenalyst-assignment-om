"""The HTTP API described by openapi.yaml. Handlers stay thin: parse, call a service function, shape the reply."""
from __future__ import annotations

import hmac
from typing import Literal

from fastapi import APIRouter, Body, Depends, Header, Query, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field

from . import activation, builds, joins, rules, service
from .config import hash_key
from .problems import ProblemError, not_found, tenant_var

Meaning = Literal[rules.MEANINGS]
ColumnType = Literal[rules.TYPES]
router = APIRouter(prefix="/v1/tenants/{tenant}")


# ------------------------------------------------------------------------------------------ models

class Strict(BaseModel):
    model_config = ConfigDict(strict=True, extra="ignore")


class ColumnIn(Strict):
    source_name: str = Field(min_length=1, max_length=200)
    meaning: Meaning
    type: ColumnType
    format: str | None = None
    can_be_empty: bool
    part_of_id: bool
    empty_values: list[str] = Field(default_factory=list)
    confidence: float | None = Field(default=None, ge=0, le=1)


class SuggestionIn(Strict):
    tenant_id: str | None = None
    dataset: str = Field(pattern=r"^[a-z][a-z0-9_]{0,62}$")
    columns: list[ColumnIn] = Field(min_length=1)


class ColumnOverride(Strict):
    source_name: str
    meaning: Meaning | None = None
    type: ColumnType | None = None
    format: str | None = None
    can_be_empty: bool | None = None
    part_of_id: bool | None = None
    empty_values: list[str] | None = None


class ApprovalIn(Strict):
    approved_by: str | None = None
    columns: list[ColumnOverride] = Field(default_factory=list)


class BuildIn(Strict):
    version: int


class JoinSideIn(Strict):
    dataset: str
    column: Meaning
    version: int | None = None


class JoinIn(Strict):
    left: JoinSideIn
    right: JoinSideIn


# ------------------------------------------------------------------------------------------ plumbing

def tenant_guard(tenant: str, request: Request, x_api_key: str | None = Header(default=None)) -> str:
    """401 for a missing or unknown key; 404 (never 403, never data) when the key belongs to another tenant."""
    owner = None
    if x_api_key:
        digest = hash_key(x_api_key)
        for known, name in request.app.state.keys.items():
            if hmac.compare_digest(known, digest):
                owner = name
    if owner is None:
        raise ProblemError(401, "unauthorized", "Unauthorized", "Send a valid key in the X-Api-Key header.")
    if owner != tenant:
        raise not_found("tenant")
    tenant_var.set(tenant)
    return tenant


def db(request: Request):
    """A transaction: committed when the handler body ends normally, rolled back on any error."""
    return request.app.state.pool.connection()


def to_columns(items: list[ColumnIn]) -> list[rules.Column]:
    return [rules.Column(c.source_name, c.meaning, c.type, c.can_be_empty, c.part_of_id, c.format,
                         tuple(c.empty_values), c.confidence) for c in items]


# ------------------------------------------------------------------------------------------ suggestions

@router.post("/suggestions", status_code=201)
def post_suggestion(body: SuggestionIn, request: Request, tenant: str = Depends(tenant_guard)):
    if body.tenant_id is not None and body.tenant_id != tenant:
        raise ProblemError(422, "invalid_suggestion", "Invalid suggestion",
                           "tenant_id does not match the tenant in the path.")
    columns = to_columns(body.columns)
    service.validate_design(columns)
    with db(request) as conn:
        return service.create_suggestion(conn, tenant, body.dataset, columns)


@router.get("/suggestions/{suggestion_id}")
def get_suggestion(suggestion_id: str, request: Request, tenant: str = Depends(tenant_guard)):
    with db(request) as conn:
        return service.present(service.get_suggestion(conn, tenant, suggestion_id))


@router.post("/suggestions/{suggestion_id}/approve")
def approve_suggestion(suggestion_id: str, request: Request, tenant: str = Depends(tenant_guard),
                       body: ApprovalIn | None = Body(default=None)):
    body = body or ApprovalIn()
    overrides = [o.model_dump(exclude_unset=True) for o in body.columns]
    with db(request) as conn:
        return service.approve(conn, tenant, suggestion_id, body.approved_by, overrides)


# ------------------------------------------------------------------------------------------ versions

@router.get("/datasets/{dataset}/versions")
def list_versions(dataset: str, request: Request, tenant: str = Depends(tenant_guard)):
    with db(request) as conn:
        return service.list_versions(conn, tenant, dataset)


@router.get("/datasets/{dataset}/versions/{version}")
def get_version(dataset: str, version: int, request: Request, tenant: str = Depends(tenant_guard)):
    with db(request) as conn:
        if not service.dataset_exists(conn, tenant, dataset):
            raise not_found("dataset")
        return service.version_detail(conn, tenant, dataset, version)


# ------------------------------------------------------------------------------------------ builds and reading

@router.post("/datasets/{dataset}/builds", status_code=202)
def start_build(dataset: str, body: BuildIn, request: Request, tenant: str = Depends(tenant_guard)):
    with db(request) as conn:
        job_id = builds.enqueue_build(conn, tenant, dataset, body.version)
    request.app.state.worker.notify()
    return {"job_id": job_id}


@router.get("/jobs/{job_id}")
def get_job(job_id: str, request: Request, tenant: str = Depends(tenant_guard)):
    with db(request) as conn:
        return builds.get_job(conn, tenant, job_id)


@router.get("/datasets/{dataset}/rows")
def get_rows(dataset: str, request: Request, tenant: str = Depends(tenant_guard), version: int | None = None,
             limit: int = Query(100, ge=1, le=builds.MAX_PAGE), cursor: str | None = None):
    with db(request) as conn:
        return builds.page_rows(conn, tenant, dataset, version, limit, cursor)


@router.get("/datasets/{dataset}/rejected")
def get_rejected(dataset: str, request: Request, version: int, tenant: str = Depends(tenant_guard),
                 limit: int = Query(100, ge=1, le=builds.MAX_PAGE), cursor: str | None = None):
    with db(request) as conn:
        return builds.page_rejected(conn, tenant, dataset, version, limit, cursor)


@router.post("/joins/check")
def check_join(body: JoinIn, request: Request, tenant: str = Depends(tenant_guard)):
    with db(request) as conn:
        return joins.check_join(conn, tenant, body.left.model_dump(), body.right.model_dump())


# ------------------------------------------------------------------------------------------ bonus: activation

@router.post("/datasets/{dataset}/versions/{version}/activate")
def activate_version(dataset: str, version: int, request: Request, tenant: str = Depends(tenant_guard)):
    with db(request) as conn:
        return activation.activate(conn, tenant, dataset, version)


@router.post("/datasets/{dataset}/versions/{version}/rollback")
def rollback_version(dataset: str, version: int, request: Request, tenant: str = Depends(tenant_guard)):
    with db(request) as conn:
        return activation.rollback(conn, tenant, dataset, version)

"""Database and API tests. They run the real app (in process) against TEST_DATABASE_URL, which is emptied first by
`make test`. Every test uses tenants of its own, so tests never see each other's rows."""
import importlib.util
import itertools
import json
import os
import uuid
from pathlib import Path

import psycopg
import pytest
from fastapi.testclient import TestClient
from psycopg.types.json import Jsonb

from schoolsync.config import Settings
from schoolsync.db import make_pool
from schoolsync.main import create_app
from schoolsync.migrate import migrate

ROOT = Path(__file__).resolve().parents[2]
TEST_URL = os.environ.get("TEST_DATABASE_URL")


@pytest.fixture(scope="session")
def db_url():
    if not TEST_URL:
        pytest.skip("Set TEST_DATABASE_URL to run the database tests")
    migrate(TEST_URL)
    spec = importlib.util.spec_from_file_location("load_seed", ROOT / "seed" / "load_seed.py")
    seed = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(seed)
    with psycopg.connect(TEST_URL, autocommit=True) as conn:
        conn.execute(seed.DDL)                 # raw_records exactly as the seed script creates it
    return TEST_URL


@pytest.fixture(scope="session")
def tenant_file(tmp_path_factory):
    path = tmp_path_factory.mktemp("tenants") / "tenants.json"
    path.write_text(json.dumps({f"key_{i}": f"tenant_{i}" for i in range(400)}))
    return path


@pytest.fixture(scope="session")
def settings(db_url, tenant_file):
    return Settings(database_url=db_url, tenants_file=tenant_file, pool_max=24, build_workers=2)


@pytest.fixture(scope="session")
def client(settings):
    with TestClient(create_app(settings)) as c:
        yield c


@pytest.fixture(scope="session")
def pool(settings):
    p = make_pool(settings)
    yield p
    p.close()


_counter = itertools.count()


class Api:
    """One tenant's view of the API, with the helpers the tests need."""

    def __init__(self, client, db_url, n):
        self.client, self.db_url, self.tenant, self.key = client, db_url, f"tenant_{n}", f"key_{n}"

    def request(self, method, path, **kw):
        return self.client.request(method, f"/v1/tenants/{self.tenant}{path}",
                                   headers={"X-Api-Key": self.key, **kw.pop("headers", {})}, **kw)

    def get(self, path, **kw):
        return self.request("GET", path, **kw)

    def post(self, path, json=None, **kw):
        return self.request("POST", path, json=json, **kw)

    def other_tenant(self, other: "Api", path: str):
        """Call another tenant's path with this tenant's key."""
        return self.client.get(f"/v1/tenants/{other.tenant}{path}", headers={"X-Api-Key": self.key})

    # -- raw data
    def make_dataset(self, rows, prefix="t") -> str:
        name = f"zz_{prefix}_{uuid.uuid4().hex[:8]}"
        self.add_rows(name, rows)
        return name

    def add_rows(self, dataset, rows):
        """rows: dicts (file 'a.csv', numbered from 1) or (file, row, dict)."""
        data = []
        for i, r in enumerate(rows, 1):
            f, n, d = r if isinstance(r, tuple) else ("a.csv", i, r)
            data.append((self.tenant, dataset, f, n, Jsonb(d)))
        with psycopg.connect(self.db_url, autocommit=True) as conn, conn.cursor() as cur:
            cur.executemany("INSERT INTO raw_records (tenant_id, dataset, source_file, source_row, row_data) "
                            "VALUES (%s, %s, %s, %s, %s)", data)

    # -- the flow
    def suggest(self, dataset, columns, expect=201):
        r = self.post("/suggestions", {"tenant_id": self.tenant, "dataset": dataset, "columns": columns})
        assert r.status_code == expect, (r.status_code, r.text[:600])
        return r.json()

    def approve(self, sid, columns=None, expect=200):
        body = {"approved_by": "tests", **({"columns": columns} if columns is not None else {})}
        r = self.post(f"/suggestions/{sid}/approve", body)
        assert r.status_code == expect, (r.status_code, r.text[:600])
        return r.json()

    def build(self, dataset, version, timeout=60):
        import time
        r = self.post(f"/datasets/{dataset}/builds", {"version": version})
        assert r.status_code == 202, r.text
        job_id, deadline = r.json()["job_id"], time.time() + timeout
        while time.time() < deadline:
            job = self.get(f"/jobs/{job_id}").json()
            if job["status"] in ("succeeded", "failed"):
                assert job["status"] == "succeeded", job
                return job
            time.sleep(0.05)
        raise AssertionError("build timed out")

    def rows(self, dataset, version=None, limit=1000):
        out, cursor = [], None
        while True:
            params = {"limit": limit, **({"version": version} if version else {}), **({"cursor": cursor} if cursor else {})}
            body = self.get(f"/datasets/{dataset}/rows", params=params).json()
            out += body["rows"]
            cursor = body["next_cursor"]
            if not cursor:
                return out

    def rejected(self, dataset, version, limit=1000):
        out, cursor = [], None
        while True:
            params = {"version": version, "limit": limit, **({"cursor": cursor} if cursor else {})}
            body = self.get(f"/datasets/{dataset}/rejected", params=params).json()
            out += body["items"]
            cursor = body["next_cursor"]
            if not cursor:
                return out

    def saved(self, dataset, columns):
        """Suggest and expect it to be approved; return the version."""
        res = self.suggest(dataset, columns)
        assert res["decision"] == "approved", res
        return res["version"]


@pytest.fixture
def api(client, db_url):
    return Api(client, db_url, next(_counter))


@pytest.fixture
def api2(client, db_url):
    return Api(client, db_url, next(_counter))

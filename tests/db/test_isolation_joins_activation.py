"""Tenant isolation, join checks, and the activate / rollback bonus."""
from .helpers import col

ID = col("Code", "student_id", pid=True)


def test_isolation_between_tenants(api, api2, client):
    ds = api.make_dataset([{"Code": "A1"}])
    version = api.saved(ds, [ID])
    api.build(ds, version)
    sid = api.suggest(ds, [ID])["suggestion_id"]
    job_id = api.post(f"/datasets/{ds}/builds", {"version": version}).json()["job_id"]
    for path in (f"/datasets/{ds}/versions", f"/datasets/{ds}/rows", f"/suggestions/{sid}", f"/jobs/{job_id}"):
        assert api2.other_tenant(api, path).status_code == 404, path       # never 403
    # the other tenant's key sees nothing of this dataset under its own path either
    assert api2.get(f"/datasets/{ds}/rows").status_code == 404
    assert api2.get(f"/jobs/{job_id}").status_code == 404
    assert client.get(f"/v1/tenants/{api.tenant}/datasets/{ds}/versions").status_code == 401
    assert client.get(f"/v1/tenants/{api.tenant}/datasets/{ds}/versions",
                      headers={"X-Api-Key": "nope"}).status_code == 401
    # the same dataset name in two tenants stays apart
    api2.add_rows(ds, [{"Code": "B1"}, {"Code": "B2"}])
    v2 = api2.saved(ds, [ID])
    api2.build(ds, v2)
    assert [r["student_id"] for r in api.rows(ds, version)] == ["A1"]
    assert [r["student_id"] for r in api2.rows(ds, v2)] == ["B1", "B2"]


def test_errors_are_problem_json_without_stack_traces(api):
    r = api.get("/datasets/nothing_here/rows")
    assert r.status_code == 404 and r.headers["content-type"].startswith("application/problem+json")
    body = r.json()
    assert {"type", "title", "status", "detail", "request_id"} <= body.keys()
    assert "Traceback" not in r.text


def test_join_check(api):
    students = api.make_dataset([{"Code": f"S{i}"} for i in range(1, 11)], "stu")
    att = api.make_dataset([{"Code": f"S{i % 10 + 1}", "Day": f"d{i}", "St": "P"} for i in range(30)], "att")
    vs = api.saved(students, [ID])
    va = api.saved(att, [ID, col("Day", "date", pid=True), col("St", "attendance_status")])
    # not built yet -> 409, unknown column -> 422, unknown dataset -> 404
    body = {"left": {"dataset": students, "column": "student_id"}, "right": {"dataset": att, "column": "student_id"}}
    assert api.post("/joins/check", body).status_code in (409, 422)
    api.build(students, vs)
    api.build(att, va)
    r = api.post("/joins/check", body)
    assert r.status_code == 200, r.text
    res = r.json()
    assert res["left_unique"] and not res["right_unique"] and res["match_rate"] == 1.0
    assert res["kind"] == "one_to_many"
    bad = {"left": {"dataset": students, "column": "nope"}, "right": body["right"]}
    assert api.post("/joins/check", bad).status_code == 422
    gone = {"left": {"dataset": "missing_ds", "column": "student_id"}, "right": body["right"]}
    assert api.post("/joins/check", gone).status_code == 404


def test_activate_and_rollback(api):
    ds = api.make_dataset([{"Code": f"S{i}", "Marks": str(i)} for i in range(1, 51)])
    v1 = api.saved(ds, [ID, col("Marks", "marks", "integer")])
    widened = api.suggest(ds, [ID, col("Marks", "marks", "decimal")])
    assert widened["version"] == 2
    assert api.post(f"/datasets/{ds}/versions/2/rollback").status_code == 409         # not active
    assert api.post(f"/datasets/{ds}/versions/1/activate").json()["active_version"] == 1
    assert api.get(f"/datasets/{ds}/rows").json()["version"] == 1
    assert api.post(f"/datasets/{ds}/versions/2/activate").json()["active_version"] == 2
    assert api.get(f"/datasets/{ds}/rows").json()["version"] == 2
    assert api.post(f"/datasets/{ds}/versions/2/rollback").json()["active_version"] == 1
    assert api.get(f"/datasets/{ds}/rows").json()["version"] == 1
    assert api.post(f"/datasets/{ds}/versions/1/rollback").status_code == 409          # nothing earlier
    assert api.post(f"/datasets/{ds}/versions/9/activate").status_code == 404


def test_activation_is_refused_when_rows_would_be_lost(api):
    ds = api.make_dataset([{"Code": f"S{i}", "Marks": str(i)} for i in range(1, 3001)])
    api.saved(ds, [ID, col("Marks", "marks", "text")])
    res = api.suggest(ds, [ID, col("Marks", "marks", "integer")])
    assert res["change_type"] == "other"
    api.approve(res["suggestion_id"])                                       # a person approves the type change
    api.add_rows(ds, [("b.csv", 1, {"Code": "Z1", "Marks": "ten"})])        # fine as text, lost as integer
    assert api.post(f"/datasets/{ds}/versions/1/activate").status_code == 200
    r = api.post(f"/datasets/{ds}/versions/2/activate")
    assert r.status_code == 409 and r.json()["type"] == "/problems/activation_refused"
    assert api.get(f"/datasets/{ds}/rows").json()["version"] == 1           # still serving version 1

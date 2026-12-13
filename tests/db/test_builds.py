"""Suggestions, versions and builds, end to end through the API against a real PostgreSQL."""
import concurrent.futures as cf

import psycopg
import pytest

from .helpers import check, col

ID = col("Code", "student_id", pid=True)


def test_clean_suggestion_is_approved_and_versioned(api):
    ds = api.make_dataset([{"Code": "A1", "Marks": "5"}, {"Code": "A2", "Marks": "7"}])
    res = api.suggest(ds, [ID, col("Marks", "marks", "integer")])
    assert res["decision"] == "approved" and res["version"] == 1 and res["change_type"] == "first_version"
    again = api.suggest(ds, [ID, col("Marks", "marks", "integer")])            # identical design: same version
    assert again["version"] == 1
    assert [v["version"] for v in api.get(f"/datasets/{ds}/versions").json()["versions"]] == [1]


def test_failing_data_check_needs_review_and_blocks_approval(api):
    ds = api.make_dataset([{"Code": "A1", "Marks": "x"}, {"Code": "A1", "Marks": "7"}])
    res = api.suggest(ds, [ID, col("Marks", "marks", "integer")])
    assert res["decision"] == "needs_review" and res["version"] is None
    assert not check(res, "type_cast", "Marks")["passed"] and not check(res, "id_unique")["passed"]
    r = api.post(f"/suggestions/{res['suggestion_id']}/approve", {"approved_by": "tests"})
    assert r.status_code == 409 and r.json()["type"] == "/problems/checks_failed"
    assert api.get(f"/datasets/{ds}/versions").json()["versions"] == []


def test_missing_column_is_rejected(api):
    ds = api.make_dataset([{"Code": "A1"}])
    res = api.suggest(ds, [ID, col("Nope", "marks", "integer", empty=True)])
    assert res["decision"] == "rejected" and not check(res, "column_exists", "Nope")["passed"]


def test_build_reasons_and_counts(api):
    rows = [{"Code": f"S{i}", "Marks": str(i)} for i in range(1, 2001)]            # 2000 good rows
    ds = api.make_dataset(rows)
    version = api.saved(ds, [ID, col("Marks", "marks", "integer", empty=True)])
    api.add_rows(ds, [("b.csv", 1, {"Code": "S1", "Marks": "9"}),               # duplicate id of a row in a.csv
                      ("b.csv", 2, {"Code": "N1", "Marks": "abc"}),             # cannot convert
                      ("b.csv", 3, {"Code": "  ", "Marks": "4"}),               # empty id
                      ("b.csv", 4, {"Code": "N2", "Marks": ""})])               # empty marks is allowed
    job = api.build(ds, version)
    assert (job["rows_received"], job["rows_loaded"], job["rows_rejected"]) == (2004, 2001, 3)
    rejected = {(r["source_file"], r["source_row"], r["reason"]): r for r in api.rejected(ds, version)}
    assert set(rejected) == {("b.csv", 1, "duplicate_id"), ("b.csv", 2, "cannot_convert"), ("b.csv", 3, "empty_not_allowed")}
    assert rejected[("b.csv", 1, "duplicate_id")]["value"] == "S1" and rejected[("b.csv", 1, "duplicate_id")]["column"] is None
    assert rejected[("b.csv", 2, "cannot_convert")]["value"] == "abc"
    loaded = api.rows(ds, version, limit=300)
    assert len(loaded) == 2001
    assert (loaded[0]["source_file"], loaded[0]["source_row"]) == ("a.csv", 1)       # the lowest source row keeps the id
    assert next(r for r in loaded if r["student_id"] == "N2")["marks"] is None


def test_rebuild_does_not_duplicate_and_two_bad_values_count_one_row(api):
    ds = api.make_dataset([{"Code": f"S{i}", "Marks": "1", "Born": "25/12/2010"} for i in range(1, 3001)])
    cols = [ID, col("Marks", "marks", "integer"), col("Born", "date_of_birth", "date", format="DD/MM/YYYY")]
    version = api.saved(ds, cols)
    api.add_rows(ds, [("b.csv", 1, {"Code": "Z1", "Marks": "q", "Born": "99/99/9999"})])
    first = api.build(ds, version)
    second = api.build(ds, version)
    assert (first["rows_received"], first["rows_loaded"], first["rows_rejected"]) == (3001, 3000, 1)
    assert (second["rows_loaded"], second["rows_rejected"]) == (3000, 1)
    assert len(api.rows(ds, version)) == 3000
    assert len(api.rejected(ds, version)) == 2                                  # one rejected row, two rejected values


def test_paging_is_stable_and_limits_are_checked(api):
    ds = api.make_dataset([("f2.csv", i, {"Code": f"B{i}"}) for i in range(1, 8)] +
                          [("f1.csv", i, {"Code": f"A{i}"}) for i in range(1, 8)])
    version = api.saved(ds, [ID])
    api.build(ds, version)
    got = [(r["source_file"], r["source_row"]) for r in api.rows(ds, version, limit=3)]
    assert got == [("f1.csv", i) for i in range(1, 8)] + [("f2.csv", i) for i in range(1, 8)]
    assert api.get(f"/datasets/{ds}/rows", params={"limit": 0}).status_code == 422
    assert api.get(f"/datasets/{ds}/rows", params={"limit": 1001}).status_code == 422
    assert api.get(f"/datasets/{ds}/rows", params={"cursor": "garbage"}).status_code == 422


def test_hostile_names_never_reach_sql_text(api):
    evil = 'x"; DROP TABLE raw_records; --'
    ds = api.make_dataset([{evil: "A1", "it's": "7"}, {evil: "A2", "it's": "8"}])
    version = api.saved(ds, [col(evil, "student_id", pid=True), col("it's", "marks", "integer", empty=True,
                                                                   empty_values=["'; DELETE FROM raw_records; --"])])
    api.build(ds, version)
    assert [r["student_id"] for r in api.rows(ds, version)] == ["A1", "A2"]
    with psycopg.connect(api.db_url) as conn:
        assert conn.execute("SELECT count(*) FROM raw_records WHERE tenant_id = %s AND dataset = %s",
                            (api.tenant, ds)).fetchone()[0] == 2
    r = api.get(f"/datasets/{ds}/rows", params={"version": "1; DROP TABLE raw_records"})
    assert r.status_code == 422


def test_versions_are_immutable_and_changes_are_classified(api):
    ds = api.make_dataset([{"Code": "A1", "Marks": "5"}])
    api.saved(ds, [ID, col("Marks", "marks", "integer")])
    widened = api.suggest(ds, [ID, col("Marks", "marks", "decimal")])
    assert widened["change_type"] == "type_widened" and widened["decision"] == "approved" and widened["version"] == 2
    with psycopg.connect(api.db_url, autocommit=True) as conn:
        with pytest.raises(psycopg.Error):
            conn.execute("UPDATE dataset_versions SET dataset = dataset WHERE tenant_id = %s", (api.tenant,))
        with pytest.raises(psycopg.Error):
            conn.execute("DELETE FROM dataset_versions WHERE tenant_id = %s", (api.tenant,))


def test_concurrent_identical_suggestions_make_one_version(api):
    ds = api.make_dataset([{"Code": "A1", "Marks": "5"}])
    cols = [ID, col("Marks", "marks", "integer")]
    with cf.ThreadPoolExecutor(8) as ex:
        results = list(ex.map(lambda _: api.suggest(ds, cols), range(8)))
    assert {r["version"] for r in results} == {1}
    assert len(api.get(f"/datasets/{ds}/versions").json()["versions"]) == 1

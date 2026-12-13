# SchoolSync: Schema Registry & Clean-Table Service

A FastAPI + PostgreSQL service that takes the raw rows schools send us (`raw_records`), checks a suggested table design
against the real data, saves approved designs as immutable versions, and builds typed clean tables from them.
Bad values are never silently dropped: every one is kept in a rejected list with the file, the row and the reason.

- Python 3.11+, FastAPI, PostgreSQL 16 (psycopg 3). No Docker.
- The API is exactly `openapi.yaml` (unchanged, see `docs/OPENAPI_NOTES.md`). The public tests are unchanged.
- Design decisions and trade-offs: `docs/ADR.md`. Pull request text: `docs/PR_DESCRIPTION.md`.

## Quick start

You need Python 3.11+ and PostgreSQL 16 with two empty databases (one for the service, one for tests).

```bash
createdb schoolsync && createdb schoolsync_test        # or any two empty databases
cp .env.example .env                                   # edit DATABASE_URL / TEST_DATABASE_URL if yours differ
make setup migrate seed run                            # service on http://localhost:8000
```

In another terminal: `make test` (see below). Term 2 data: `make seed-term2`.

| Target | What it does |
| --- | --- |
| `make setup` | creates `.venv` and installs `requirements.txt` |
| `make migrate` | applies `migrations/*.sql` (recorded in `schema_migrations`, safe to run again, uses an advisory lock) |
| `make seed` / `make seed-term2` | runs the supplied `seed/load_seed.py` (term 1 / term 2 rows) |
| `make run` | starts the API on `$PORT` (default 8000) |
| `make unit` | unit tests only (no database) |
| `make test` | resets `TEST_DATABASE_URL`, then runs unit tests, database tests, and `tests/public` against a throwaway service on port 8765, first with term 1 data and again after loading term 2 |

`make test` never touches `DATABASE_URL`: `scripts/reset_test_db.py` refuses to empty a database whose name does not
contain `test` or that equals `DATABASE_URL`.

## Settings (environment or `.env`)

| Variable | Default | Meaning |
| --- | --- | --- |
| `DATABASE_URL` | required | the service database (also holds `raw_records`) |
| `TEST_DATABASE_URL` | none | used by `make test` only |
| `TENANTS_FILE` | `seed/tenants.json` | `{api_key: tenant}`; keys are hashed (sha256) in memory at start-up |
| `DB_POOL_MIN` / `DB_POOL_MAX` | 2 / 16 | connection pool size |
| `BUILD_WORKERS` | 2 | background threads that run builds |
| `LOG_LEVEL` | INFO | logs are JSON lines with a `request_id` |

## How it behaves (the short version)

- **Keys and tenants.** `X-Api-Key` selects the school group. Missing or unknown key: 401. Another group's path: 404
  (never 403, so existence is not revealed). Errors are `application/problem+json` with a `request_id`; no stack traces.
- **Suggestions.** `POST /suggestions` runs every check on the real rows (one aggregate query plus sample queries for
  failing checks, each sample list up to 10 rows). Decision: `rejected` if a column is missing, `needs_review` if any
  other check fails or a person must look at the change, otherwise `approved` and a new version is saved.
  Saving an identical design to the latest version returns that version. Approval (`/approve`) re-runs the checks and
  answers 409 `checks_failed` if a data check still fails.
- **Versions** are immutable (a database trigger enforces it) and numbered per (tenant, dataset).
- **Builds** are queued in `build_jobs` and run by worker threads. A build writes one new table `clean_<job>` in a
  single transaction and swaps a pointer, so readers see the old table or the new one, never half of a rebuild.
  `rows_received = rows_loaded + rows_rejected`.
- **Reading** `rows` and `rejected` uses keyset paging (`next_cursor`), ordered by source file and row; `limit` is 1 to 1000.
- **Joins** (`/joins/check`) run in SQL over the clean tables and report uniqueness, match rate, join kind, double counts.
- **Bonus.** `POST .../versions/{v}/activate` builds on demand, refuses (409) if rows would be lost or numeric column sums
  differ, then swaps the `live_<id>` view in one transaction. `.../rollback` returns to the previous active version.

## Layout

```
schoolsync/rules.py      pure rules: trimming, casts, dates, change types, decision (reference implementation)
schoolsync/sqlcast.py    the same casts as SQL, built once and used by both checks and builds
schoolsync/checks.py     runs all checks
schoolsync/service.py    suggestions, approval, versions
schoolsync/builds.py     job queue, build, paging
schoolsync/joins.py      join checks
schoolsync/activation.py activate / rollback (bonus)
schoolsync/api.py        routes; main.py app factory; problems.py errors and logging
migrations/              001_init.sql, 002_activation.sql
tests/unit               rules, no database
tests/db                 SQL-versus-rules parity, builds, isolation, joins, activation (real PostgreSQL)
tests/public             the supplied tests, unchanged
```

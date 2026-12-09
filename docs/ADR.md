# ADR 001: One SQL definition of "clean", versions as data, builds as swapped tables

Status: accepted. Scope: SchoolSync schema registry and clean-table service.

## Context

Schools send messy files. We store every cell as text in `raw_records` (JSONB). Each school group (tenant) gets a
suggested table design per dataset; a person approves it, and from then on clean typed tables are built from the raw rows.
Wrong data must never leak between groups, a bad value must never vanish silently, and a rebuild must never show a
reader half a table. Data is 3.7 lakh rows today; the target is about 50 school groups and 10 times the data.

## Decisions

1. **One SQL definition of trimming, emptiness and casting.** `sqlcast.stage_sql()` builds the query that checks and builds
   both use, so a value can never pass a check and then fail the build. `rules.py` holds the same rules in plain Python
   as the reference; `tests/db/test_sql_matches_rules.py` compares both on a corpus of awkward values plus fuzz cases.
   Three layers with `OFFSET 0` fences stop Postgres from re-evaluating a cast once per use (250k rows: check ~3.5 s,
   build ~2.6 s).
2. **School text is only ever a bind parameter.** Column names, empty-value lists, tenant and dataset all go in as
   parameters. The only identifiers in SQL text are ones we generate (`clean_<job>`) or the fixed meaning enum, and both
   pass through `quote_ident`. Hostile column names are in the tests.
3. **Tenant from the key, never from the URL.** The key (hashed) picks the tenant; a path for another tenant is 404, not
   403. Every query filters on `tenant_id`; job and suggestion ids are looked up together with the tenant.
4. **Versions are immutable rows.** A trigger rejects UPDATE and DELETE. Numbers are per (tenant, dataset), assigned under
   an advisory lock, so concurrent identical suggestions give one version.
5. **A build makes a new table and swaps a pointer.** One transaction: stage, record rejected values, create `clean_<job>`,
   update `version_builds`. The old table is dropped after commit; readers retry once if it vanished mid-read. Rebuilds
   cannot duplicate rows and readers never see a partial table. Cost: briefly two copies of the data.
6. **Queue in PostgreSQL, not Celery or Redis.** `build_jobs` plus `SELECT ... FOR UPDATE SKIP LOCKED` worker threads. The
   brief allows no extra services, jobs are few and long, and the job row is the status the API returns. Jobs that were
   running at a crash are re-queued at start-up; orphan clean tables are swept.
7. **Keyset paging** on (source_file, source_row, raw id) with opaque cursors. No OFFSET, so page 4,000 costs the same as page 1.
8. **Judgement calls made on the brief's wording:** day equal to month counts as ambiguous (the brief defines ambiguity as
   "also valid with day and month swapped"); `5.` is not a decimal; month names are case-insensitive; a rename means one
   removed plus one added column of the same meaning and type; limit above 1000 is 422.

## Scaling to 50 school groups and 10x data

Raw rows are filtered by `(tenant_id, dataset)`, which the starter index covers, and each build reads only one dataset,
so cost grows with the dataset, not the number of groups. At 10x (about 37 lakh rows, a 25-lakh-row attendance table)
a check or build would take roughly 30 to 40 seconds on this machine: acceptable, but worth watching. What I would do
next, in order: (a) list-partition `raw_records` by tenant; (b) move builds to a separate worker process with a lease and
heartbeat so a stuck job is detected rather than only recovered at start-up; (c) stream the check's sample queries with
the aggregate in one pass; (d) per-tenant limits on concurrent builds so one group cannot starve the others.

## Production notes (not done here)

API keys belong hashed in a table with rotation, not in a file. The pool should be sized against `max_connections` with
PgBouncer in transaction mode (the advisory locks used here are transaction-scoped, so that is safe). Metrics for queue depth and build time.

## Consequences

Good: one place to fix a cast; builds are atomic; the queue needs nothing new to run. Costs: a rebuild briefly doubles
storage for that table; the in-process worker means a very heavy build competes with the API for CPU.

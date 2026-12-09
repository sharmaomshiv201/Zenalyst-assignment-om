# Schema registry and clean-table service

## What this does

Implements the SchoolSync API from `openapi.yaml` on FastAPI and PostgreSQL 16:

- **Suggestions and checks.** Every check in the spec runs on the real raw rows, with up to 10 sample rows per failing check.
  Decision is `rejected`, `needs_review` or `approved`; approved designs are saved as immutable versions.
- **Builds.** Queued in PostgreSQL, run by worker threads, one transaction per build, swapped in by pointer. Bad values go
  to a rejected list with file, row, column and reason (`cannot_convert`, `empty_not_allowed`, `duplicate_id`).
- **Reads.** Keyset paging for rows and rejected values. Join checks run in SQL.
- **Bonus.** Activate (with a loss check) and rollback through a swapped `live_<id>` view.
- **Isolation.** Tenant comes from the API key; another group's path is 404. All school-supplied text is a bind parameter.

## How to run it

```bash
cp .env.example .env && make setup migrate seed run
make test
```

## How it was tested

- 105 unit tests of the pure rules (`tests/unit`).
- 16 database tests (`tests/db`) on real PostgreSQL: SQL casts against the Python rules on a corpus and fuzz values,
  build counts and reasons, duplicate IDs, rebuilds, paging, hostile column names, immutability, concurrent identical
  suggestions, isolation, joins, activation and rollback.
- The 22 public tests, unchanged: with term 1 loaded 20 pass and 2 (term 2 only) skip; after loading term 2, 10 pass and 12 (term 1 only) skip, as designed.
- Timings on the dev machine: 250k-row attendance build about 2.6 s; its suggestion check about 3.5 s; paging all 250k rows about 4.5 s.

## Decisions worth a look

See `docs/ADR.md`. In short: one SQL definition of casting shared by checks and builds; PostgreSQL as the job queue;
new table plus pointer swap for builds; immutable versions.

## openapi.yaml

Unchanged. Where the spec left room, see `docs/OPENAPI_NOTES.md`.

## What I would do next

1. Partition `raw_records` by tenant and add per-tenant build limits before reaching 50 groups.
2. Move build workers to their own process with a lease and heartbeat.
3. Keep API keys hashed in a table with rotation; add metrics for queue depth and build time.
4. A stress test of the activate/rollback read stream under load (only checked by hand and one test so far).

## Not done / known limits

- Checked from a fresh `git clone` with new empty databases (`make setup migrate seed test`, all green). Not tried on a second physical machine.
- A rebuild briefly holds two copies of a table.

🤖 Generated with [Claude Code](https://claude.com/claude-code)

https://claude.ai/code/session_01EqZo6hvjar4uKGrb7k7qLz

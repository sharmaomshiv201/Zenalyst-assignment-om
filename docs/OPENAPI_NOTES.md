# Notes on openapi.yaml

`openapi.yaml` is unchanged: no paths, fields, status codes or enums were altered, and the public tests are untouched.

Places where the spec left room and what this service does:

- **`limit` outside 1..1000** on `rows` and `rejected` returns 422 (problem+json).
- **Bad `cursor`** returns 422 `invalid_cursor`; use `next_cursor` exactly as given.
- **`duplicate_id` rejected items** have `column: null` and `value` equal to the ID (ID columns joined with ` | `).
- **Approval that still fails a data check** returns 409 `checks_failed`, with the check result under `result`.
- **Join errors** are checked in the order 404 (unknown dataset), 422 (unknown column or type mismatch), 409 (not built yet).
- **Bonus endpoints** (`activate`, `rollback`) return `{dataset, active_version}`; refusals are 409 with type
  `activation_refused`, `not_active`, `nothing_to_roll_back_to` or `not_built`.
- **`date_ambiguous`**: a date whose day equals its month (05/05/2026) counts as ambiguous, following the spec's wording
  ("also a valid date with day and month swapped").

# SchoolSync: schema registry and clean-table service

Checks AI-suggested table designs against the raw rows schools send, saves approved designs as immutable versions,
builds typed clean tables from them, and says whether two tables can be joined without double counting.
The API is exactly `openapi.yaml`. Design choices are in [docs/adr/0001](docs/adr/0001-schema-registry-and-clean-tables.md).

## Run it

You need Python 3.11+ and PostgreSQL 16 (no Docker). Create two empty databases, one for the service and one for the
tests, then:

```bash
cp .env.example .env          # set DATABASE_URL and TEST_DATABASE_URL
make setup migrate seed run   # API on http://localhost:8000
```

In another terminal:

```bash
make test                     # unit tests, database tests, then tests/public against the running service
make seed-term2 && make test  # term 2 rows arrive; the term 2 tests run, the term 1 number tests skip
make lint                     # ruff
```

`make test-public` starts the service itself if nothing answers at `BASE_URL`. The database tests wipe
`TEST_DATABASE_URL` on every run, so they refuse to start if it is the same as `DATABASE_URL`.
Real environment variables override `.env`. Settings: `DATABASE_URL`, `TEST_DATABASE_URL`, `BASE_URL`,
`TENANTS_FILE` (default `seed/tenants.json`), `BUILD_WORKERS` (2), `DB_POOL_SIZE` (10), `LOG_LEVEL` (INFO),
`STATEMENT_TIMEOUT_MS` (30000) and `IDLE_IN_TRANSACTION_TIMEOUT_MS` (60000). The last two are PostgreSQL limits on
the API's connections: a slower statement is cancelled and answered with a 503 `timeout` problem, and a transaction
left idle is ended so it can't hold locks. Builds lift both for their own transactions (`app/db/pool.py`).
No `make` on Windows? Run the commands in the Makefile.

CI (`.github/workflows/ci.yml`) runs the same commands on Ubuntu with Python 3.11 and the runner's PostgreSQL 16:
`make setup migrate seed lint test`, then term 2 (`make seed-term2 test-public`).

Try it:

```bash
curl -s -X POST localhost:8000/v1/tenants/green_valley/suggestions -H "X-Api-Key: gv_live_7f3a9c51e2" \
  -H "Content-Type: application/json" -d @suggestions/term_1/green_valley_exam_marks.json
```

## How a table moves through the service

1. **Check** (`POST /suggestions`): one streaming pass over the raw rows runs every check in
   `app/rules/checks.py`: column exists, type_cast (at most 0.1% failures), leading zeros, ambiguous dates, not empty,
   ID present / not empty / unique. Each check reports checked, failed, failure rate and up to 10 sample rows.
   Approved designs are saved straight away; anything else is `needs_review` (or `rejected` if a column is missing).
2. **Approve** (`POST /suggestions/{id}/approve`): a person changes columns (type, ID, empty values...). Data checks
   must then pass (else 409 with the new result); judgement checks and changes that need a person are accepted.
3. **Version**: numbered 1, 2, 3 per table, never changed (a database trigger enforces it), each with what changed
   from the previous one. The same design submitted again returns the existing version.
4. **Build** (`POST /datasets/{d}/builds` → 202 + job): rows are converted with the same casting code as the checks
   and loaded with COPY; every raw row is loaded or rejected with a reason (`rows_received = loaded + rejected`).
   Readers keep the previous build until the new one commits.
5. **Read** (`GET /rows`, `GET /rejected`) page by page with opaque cursors; **join check** (`POST /joins/check`)
   measures uniqueness, match rate and double counting on the clean tables.
6. **Activate / roll back** (bonus): switch the version readers see, refused if rows would be lost or totals change.

## Code map

```
app/rules/      the rules as plain functions: casting, checks, change types, design, row conversion, joins
app/db/         SQL: raw_records reads, registry (datasets, versions, suggestions), build jobs, clean tables
app/services/   orchestration: suggestions, builder + background worker, reading, activation
app/api/        FastAPI routes, request schemas, cursors
app/tenancy.py  X-Api-Key -> school group, enforced as a router dependency
app/problems.py application/problem+json errors     app/logs.py  JSON logs with request_id and tenant
migrations/     Alembic (plain SQL)                   tests/unit, tests/db, tests/public
```

## Where to look first
- Why checks and builds can never disagree: `app/rules/casting.py`.
- How a build stays invisible until it's complete: `app/services/builder.py` (`_build`, `_swap_in`).
- How names from school files are kept out of SQL: `app/db/clean.py` (module docstring) and `tests/db/test_safety.py`.
- Isolation between school groups: `app/tenancy.py` and `test_another_groups_key_sees_nothing`.

## Logs and errors
Every response carries `X-Request-ID` (yours if you send one). Logs are one JSON object per line with `request_id`
and `tenant`; build logs carry the job id and the request that started it. Errors are `application/problem+json`;
`type` ends with a short code (`not_found`, `not_built`, `checks_failed`, `invalid_request`, ...). Stack traces go to
the logs only.

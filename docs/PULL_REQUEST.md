# SchoolSync schema registry and clean-table service

## What it does
Implements every endpoint in `openapi.yaml`, including the bonus activate / rollback:
- Checks AI suggestions against the raw rows and decides approved / needs_review / rejected, with the numbers and
  sample rows behind every check. All the term 1 wrong suggestions are caught: leading-zero IDs typed as integers,
  a date format that fits most rows, an ID that repeats, too many values that can't convert, ambiguous dates,
  blank required values, an integer class column holding "LKG".
- Approval with column changes, immutable versions with change types, idempotent saves.
- Background builds (202 + job) that stream rows through the shared casting code into COPY; every raw row is loaded
  or rejected with a reason; rebuilding replaces, never duplicates; versions live side by side.
- Paged rows and rejected values, join checks decided from the data, school groups kept apart (404, never 403).
- Activation and rollback that never show readers a half-built table or a mix of versions.
- PostgreSQL time limits on the API's connections: a statement over 30 s is cancelled and answered with a 503
  `timeout` problem, and a transaction left idle for 60 s is ended, so a stuck request can't hold the lock a build's
  pointer swap waits for. Builds are long by design and lift both limits for their own transactions only.

## How to test
```bash
cp .env.example .env    # two empty databases: DATABASE_URL and TEST_DATABASE_URL
make setup migrate seed
make test               # 124 unit + 37 database tests, then the 22 public tests (term 1)
make seed-term2 && make test-public   # term 2 tests
```
CI (`.github/workflows/ci.yml`) runs exactly this on Ubuntu with Python 3.11 and the runner's own PostgreSQL 16,
no Docker, on every pull request. Green Valley attendance (2,50,000 rows) builds in a few seconds on a laptop.

## Design in one paragraph
One casting module serves both the checks and the builds, so they can't disagree. A build is a single transaction
that creates `clean.b_<build id>`, loads it with COPY, moves repeated IDs out in SQL and swaps the version's pointer;
readers hold the pointer `FOR SHARE`, so a swap waits for them and nobody sees a half-built table. The job queue is
the `builds` table (`FOR UPDATE SKIP LOCKED`). Details and rejected alternatives: `docs/adr/0001-...`.

## Before this goes to production
In the order I'd do them.

**Running it**
1. Build workers as their own deployment, and API processes that run no builds (`BUILD_WORKERS=0`, which the
   setting doesn't allow yet). The queue already supports this: claiming uses `SKIP LOCKED`, and a dead worker's job
   is requeued by its heartbeat.
2. Activation as a background job (202 + job, like builds). Today an activation that needs a build runs it inside the
   request. After this change no request does long work, and the API statement limit can drop from 30 s to about 5 s.
3. Migrations as a release step (`alembic upgrade head` before the new code starts), written expand-then-contract
   so old and new code can run side by side during a deploy.
4. PgBouncer in transaction mode once there are many API processes. Then the time limits move onto the database
   role (`ALTER ROLE ... SET statement_timeout`), because a session setting doesn't follow a pooled connection. The
   builds' `SET LOCAL` works the same either way. Also a `lock_timeout` with a retry on the swap, so a slow reader
   delays one build instead of making every other reader queue behind the waiting swap.

**Bigger files and more school groups (50 groups, files 10x bigger)**
5. Partition `raw_records` by school group, and use binary COPY in builds. Conversion is the slow part, so the next
   step is converting each source file in parallel.
6. Fair claiming in the build queue (round-robin across school groups), so one group's big upload can't hold
   every worker.
7. Retention: drop the clean tables (and their rejected values) of versions that aren't active and haven't been read
   for N days. They can always be rebuilt from `raw_records` and the saved version.

**Security**
8. API keys stored hashed in the database, with rotation and expiry, instead of `seed/tenants.json`. Secrets come
   from the platform's secret store. Add rate limits per key.
9. A database role per school group plus row-level security, if groups ever get SQL access to their dashboard
   views.

**Seeing what it does**
10. Metrics: build duration, queue depth and oldest queued job, rows rejected per reason, 503 timeouts, waits for a
    pool connection. Alerts on failed builds and on queue age. Traces (OpenTelemetry) carrying the `request_id`
    that build logs already record.
11. Backups with point-in-time recovery for the registry tables. Clean tables are derived data and can be rebuilt.

**CI**
12. Locked dependencies (pip-tools with hashes) and Dependabot. A coverage report. A nightly job that builds a
    synthetic dataset ten times the size of Green Valley's attendance file and fails if build time regresses.

## Assumptions and things I'm unsure about
- IDs in the check are compared as trimmed text (the contract says so); in the build they're compared as typed values,
  because that's what the clean table holds (`0078` and `78` in an integer ID are the same student there).
- `DD-Mon-YYYY` month names are matched case-insensitively (`05-jul-2026` converts); everything else is exact.
- `5.` is not a decimal (a fractional part needs digits); numbers outside BIGINT don't convert to integer.
- Renaming a required column is a rename, not a removal, so it doesn't need a person by itself.
- A rejected suggestion can still be approved if the changes fix it; data checks run again either way.
- Order "by source_file" uses the database's collation; paging uses the row's position from the build.
- "The same design" is compared with the latest version only, as the contract says: designs A, B, A make
  versions 1, 2 and 3 (version 3 is a deliberate return to A, with its own history).
- A second build request while one for the same version is still queued returns that job instead of
  queueing another (it hasn't read any rows yet, so the result is the same).

See `docs/openapi-notes.md` for what I'd change in the API.

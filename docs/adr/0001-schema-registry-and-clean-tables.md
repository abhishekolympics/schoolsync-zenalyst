# ADR 0001: How SchoolSync checks, versions and builds tables

**Status:** accepted. **Context:** AI-suggested table designs must be checked against raw rows, saved as
immutable versions and built into typed tables, using Python, FastAPI and one PostgreSQL, with no other services.

## Decisions
1. **One casting module for checks and builds** (`app/rules/casting.py`). A check can never pass a value the
   build rejects, or the other way round. The rules are plain functions, unit-tested without a database.
2. **Builds stream through Python into `COPY`.** Raw rows are read with a server-side cursor in one REPEATABLE READ
   snapshot, converted with the shared code, and written with `COPY` (rejected values with a second `COPY`). Repeated
   IDs are moved out in SQL (`row_number() OVER (PARTITION BY id columns ORDER BY seq)`), then a unique index proves
   it. 2,50,000 attendance rows build in a few seconds. *Rejected:* casting in SQL. It's faster on paper, but it's a
   second copy of the rules that would drift from the checks, and Postgres date parsing is looser than the contract.
3. **One table per build, named by our id:** `clean.b_<build id>`, with columns named by `meaning` (a fixed list).
   Names from school files are only ever Python dict keys, never SQL. Every value is a parameter, and identifiers go
   through `sql.Identifier`. *Rejected:* one JSONB table (untyped, slow to aggregate); tables named after client text.
4. **A build is one transaction ending in a pointer swap.** Create, load, index, point `current_builds` at the new
   table, drop the old one, mark the job done, all in one commit. A half-built table is never visible. Readers hold
   the pointer `FOR SHARE`; the swap takes it `FOR UPDATE`, so it waits for in-flight reads before the drop.
5. **Versions are immutable in the database** (a trigger refuses UPDATE and DELETE). Numbering happens under a row
   lock on `datasets`, so concurrent approvals of one design make one version.
6. **The job queue is the `builds` table.** Worker threads claim with `FOR UPDATE SKIP LOCKED`, on their own connection
   pool so builds never starve API requests. A heartbeat thread beats every 5 s. A job left behind by a dead process
   is queued again, and an advisory lock per job means it can never run twice at once. *In production:* the same
   table drained by a separate worker deployment, scaled on its own.
7. **School groups are enforced once,** by an async dependency on the `/v1/tenants/{tenant}` router. A key on another
   group's path gets the same 404 as a missing thing. *Rejected for now:* row-level security, which only pays off
   once each group gets its own database role.
8. **(Bonus) Activation flips a pointer and a view.** `datasets.active_version` is the API's stable read place, and
   `t_<tenant>.<dataset>` is the dashboards' view. The version is built first if it's missing or stale (raw row count
   and max id). It is compared with the active build by `(source_file, source_row)`: no rows lost, same totals for
   shared number columns. Then both are flipped in one transaction. Rollback pops an activation stack.

## 50 school groups, files ten times bigger
- Tables: about 50 × 4 datasets × a few live versions. Old builds are dropped at swap time; a retention rule (keep
  the active and previous versions) bounds it further.
- Memory stays flat: a 5,000-row cursor batch and a single streaming pass for checks. Rejected values are buffered
  in memory; that is small because approval allows at most 0.1% failures, but at 10x I'd spool them to disk.
- Next steps at 10x: more workers (already supported), binary `COPY`, raw rows partitioned by school group, and
  activation as a background job instead of inside the request.

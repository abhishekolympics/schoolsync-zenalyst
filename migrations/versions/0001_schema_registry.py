"""Schema registry, suggestions, build jobs, rejected values, activations.

raw_records is created here with exactly the seed loader's DDL (IF NOT EXISTS on both sides), so the service
starts cleanly on a migrated but empty database and `make seed` still works afterwards. The loader owns its
contents; the service only reads it.
Clean tables are created by builds at run time (one per build, named clean.b_<build id>), because their
columns come from each saved version; the `clean` schema that holds them is created here.

Revision ID: 0001
"""
from alembic import op

revision = "0001"
down_revision = None
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
    -- Same as seed/load_seed.py (keep the two in step; tests/db checks the loader's DDL is a no-op after this).
    CREATE TABLE IF NOT EXISTS raw_records (
        id           BIGSERIAL PRIMARY KEY,
        tenant_id    TEXT        NOT NULL,
        dataset      TEXT        NOT NULL,
        source_file  TEXT        NOT NULL,
        source_row   INTEGER     NOT NULL,
        row_data     JSONB       NOT NULL,
        received_at  TIMESTAMPTZ NOT NULL DEFAULT now()
    );
    CREATE INDEX IF NOT EXISTS raw_records_tenant_dataset_idx
        ON raw_records (tenant_id, dataset, source_file, source_row);

    CREATE SCHEMA IF NOT EXISTS clean;

    -- One row per school group + table that has ever had a version. Also the lock that serialises
    -- version numbering, build swaps and activation for that table.
    CREATE TABLE datasets (
        tenant_id       TEXT        NOT NULL,
        dataset         TEXT        NOT NULL,
        active_version  INTEGER,
        created_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
        PRIMARY KEY (tenant_id, dataset)
    );

    CREATE TABLE schema_versions (
        tenant_id      TEXT        NOT NULL,
        dataset        TEXT        NOT NULL,
        version        INTEGER     NOT NULL CHECK (version > 0),
        columns        JSONB       NOT NULL,
        design_hash    TEXT        NOT NULL,
        change_type    TEXT        NOT NULL CHECK (change_type IN
                         ('first_version', 'column_added', 'column_removed', 'column_renamed',
                          'type_widened', 'other')),
        suggestion_id  UUID,
        approved_by    TEXT,
        created_at     TIMESTAMPTZ NOT NULL DEFAULT now(),
        PRIMARY KEY (tenant_id, dataset, version),
        FOREIGN KEY (tenant_id, dataset) REFERENCES datasets (tenant_id, dataset)
    );

    -- Versions can never be changed: enforced by the database, not only by the code.
    CREATE FUNCTION schema_versions_are_immutable() RETURNS trigger LANGUAGE plpgsql AS $$
    BEGIN
        RAISE EXCEPTION 'schema versions are immutable; save a new version instead';
    END $$;
    CREATE TRIGGER schema_versions_immutable BEFORE UPDATE OR DELETE ON schema_versions
        FOR EACH ROW EXECUTE FUNCTION schema_versions_are_immutable();

    CREATE TABLE suggestions (
        id           UUID        PRIMARY KEY,
        tenant_id    TEXT        NOT NULL,
        dataset      TEXT        NOT NULL,
        submitted    JSONB       NOT NULL,  -- the columns exactly as the model suggested them
        columns      JSONB       NOT NULL,  -- the columns after any approval changes
        decision     TEXT        NOT NULL CHECK (decision IN ('approved', 'needs_review', 'rejected')),
        version      INTEGER,
        change_type  TEXT,
        checks       JSONB       NOT NULL,
        approved_by  TEXT,
        created_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
        updated_at   TIMESTAMPTZ NOT NULL DEFAULT now()
    );

    -- A build is also its job: the queue is this table (claimed with FOR UPDATE SKIP LOCKED).
    CREATE TABLE builds (
        id             BIGSERIAL   PRIMARY KEY,
        job_id         UUID        NOT NULL UNIQUE,
        tenant_id      TEXT        NOT NULL,
        dataset        TEXT        NOT NULL,
        version        INTEGER     NOT NULL,
        status         TEXT        NOT NULL DEFAULT 'queued'
                                   CHECK (status IN ('queued', 'running', 'succeeded', 'failed')),
        rows_received  BIGINT,
        rows_loaded    BIGINT,
        rows_rejected  BIGINT,
        error          TEXT,
        raw_count      BIGINT,     -- what the build read, to tell whether new rows arrived since
        raw_max_id     BIGINT,
        request_id     TEXT,
        created_at     TIMESTAMPTZ NOT NULL DEFAULT now(),
        started_at     TIMESTAMPTZ,
        heartbeat_at   TIMESTAMPTZ,
        finished_at    TIMESTAMPTZ,
        FOREIGN KEY (tenant_id, dataset, version) REFERENCES schema_versions (tenant_id, dataset, version)
    );
    CREATE INDEX builds_queued_idx ON builds (id) WHERE status = 'queued';
    CREATE INDEX builds_running_idx ON builds (heartbeat_at) WHERE status = 'running';

    -- Which completed build readers of a version see. Swapped in one transaction when a build finishes.
    CREATE TABLE current_builds (
        tenant_id  TEXT    NOT NULL,
        dataset    TEXT    NOT NULL,
        version    INTEGER NOT NULL,
        build_id   BIGINT  NOT NULL REFERENCES builds (id),
        PRIMARY KEY (tenant_id, dataset, version),
        FOREIGN KEY (tenant_id, dataset, version) REFERENCES schema_versions (tenant_id, dataset, version)
    );

    CREATE TABLE rejected_values (
        build_id     BIGINT  NOT NULL REFERENCES builds (id) ON DELETE CASCADE,
        seq          BIGINT  NOT NULL,  -- position of the raw row in source_file, source_row order
        source_file  TEXT    NOT NULL,
        source_row   INTEGER NOT NULL,
        column_name  TEXT,              -- NULL for duplicate_id
        value        TEXT,
        reason       TEXT    NOT NULL CHECK (reason IN ('cannot_convert', 'empty_not_allowed', 'duplicate_id'))
    );
    CREATE INDEX rejected_values_page_idx ON rejected_values (build_id, seq, (coalesce(column_name, '')));

    CREATE TABLE activations (
        id            BIGSERIAL   PRIMARY KEY,
        tenant_id     TEXT        NOT NULL,
        dataset       TEXT        NOT NULL,
        kind          TEXT        NOT NULL CHECK (kind IN ('activate', 'rollback')),
        from_version  INTEGER,
        to_version    INTEGER     NOT NULL,
        created_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
        FOREIGN KEY (tenant_id, dataset) REFERENCES datasets (tenant_id, dataset)
    );
    CREATE INDEX activations_dataset_idx ON activations (tenant_id, dataset, id);
    """)


def downgrade() -> None:
    # raw_records is left alone: it holds the schools' data, which a schema downgrade must never delete.
    op.execute("""
    DROP TABLE IF EXISTS activations, rejected_values, current_builds, builds, suggestions, schema_versions,
        datasets CASCADE;
    DROP FUNCTION IF EXISTS schema_versions_are_immutable();
    DROP SCHEMA IF EXISTS clean CASCADE;
    """)

"""Preserve matching snapshots across ruleset upgrades."""

from contextlib import contextmanager

import sqlalchemy as sa
from alembic import op

revision = "78f23bcab901"
down_revision = "4f59326c2e8a"
branch_labels = None
depends_on = None

TABLE = "job_match_results"
KEY = "uq_job_match_snapshot"
FIELDS = ["document_id", "configuration_id", "profile_id"]


@contextmanager
def _preserve_sqlite_references():
    connection = op.get_bind()
    if connection.dialect.name != "sqlite":
        yield
        return

    # Alembic rebuilds this table on SQLite. Dropping it with FK enforcement
    # enabled would cascade-delete candidate_score_snapshots, including audit data.
    with op.get_context().autocommit_block():
        connection.exec_driver_sql("PRAGMA foreign_keys=OFF")
        try:
            connection.exec_driver_sql("BEGIN IMMEDIATE")
            try:
                yield
                if connection.exec_driver_sql("PRAGMA foreign_key_check").first() is not None:
                    raise RuntimeError("Matching rules migration would leave invalid references.")
            except BaseException:
                connection.exec_driver_sql("ROLLBACK")
                raise
            else:
                connection.exec_driver_sql("COMMIT")
        finally:
            connection.exec_driver_sql("PRAGMA foreign_keys=ON")


def upgrade():
    with _preserve_sqlite_references(), op.batch_alter_table(TABLE) as batch:
        batch.add_column(
            sa.Column("method_version", sa.String(60), nullable=False, server_default="legacy"),
        )
        batch.drop_constraint(KEY, type_="unique")
        batch.create_unique_constraint(KEY, [*FIELDS, "method_version"])


def downgrade():
    with _preserve_sqlite_references():
        # The old schema cannot store multiple ruleset snapshots for one profile.
        # Fail safely rather than deleting audit history to make downgrade fit.
        duplicates = op.get_bind().execute(sa.text(
            "SELECT 1 FROM job_match_results GROUP BY document_id, configuration_id, "
            "profile_id HAVING COUNT(*) > 1 LIMIT 1"
        )).first()
        if duplicates is not None:
            raise RuntimeError("Cannot downgrade while versioned match history exists.")
        with op.batch_alter_table(TABLE) as batch:
            batch.drop_constraint(KEY, type_="unique")
            batch.create_unique_constraint(KEY, FIELDS)
            batch.drop_column("method_version")

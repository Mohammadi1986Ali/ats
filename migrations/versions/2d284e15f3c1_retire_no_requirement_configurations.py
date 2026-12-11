"""Retire configurations that treated generic absence statements as criteria."""

import re

import sqlalchemy as sa
from alembic import op

revision = "2d284e15f3c1"
down_revision = "78f23bcab901"
branch_labels = None
depends_on = None

# Frozen migration rule; future wording changes must not change this revision.
_ABSENCE = re.compile(
    r"(?:no (?:specific |mandatory |required )?"
    r"(?:skills?|qualifications?|(?:skill |job )?requirements?|experience)"
    r"(?: (?:are |is )?(?:required|needed|specified|listed|defined|stated))?|none required)"
)


def _declares_none(text):
    normalized = " ".join(text.casefold().split()).strip(" -–—•*:#.!?;")
    return _ABSENCE.fullmatch(normalized) is not None


def upgrade():
    connection = op.get_bind()
    rows = connection.execute(sa.text("""
        SELECT c.id, c.job_description_snapshot, r.name, r.description, r.source_excerpt
        FROM criteria_configurations c JOIN job_criteria r ON r.configuration_id = c.id
        WHERE c.status = 'APPROVED'
    """))
    affected = {row[0] for row in rows if any(_declares_none(value) for value in row[1:])}
    if affected:
        # Keep criteria, match/score snapshots and reviews intact for audit. The
        # active-configuration checks no longer consider them current.
        connection.execute(sa.text("""
            UPDATE criteria_configurations
            SET status = 'SUPERSEDED', revision = revision + 1
            WHERE id = :id AND status = 'APPROVED'
        """), [{"id": config_id} for config_id in sorted(affected)])


def downgrade():
    # Downgrading code must not reactivate invalid scoring configurations.
    pass

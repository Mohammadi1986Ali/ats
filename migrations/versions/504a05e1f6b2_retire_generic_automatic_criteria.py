"""Retire automatically activated category labels that cannot be scored as skills."""

import sqlalchemy as sa
from alembic import op

revision = "504a05e1f6b2"
down_revision = "2d284e15f3c1"
branch_labels = None
depends_on = None


def upgrade():
    # Keep manual approvals, criteria and historical results for audit. The
    # matching service already excludes results for superseded configurations.
    op.execute(sa.text("""
        UPDATE criteria_configurations
        SET status = 'SUPERSEDED', revision = revision + 1
        WHERE status = 'APPROVED'
          AND approved_by IN ('SYSTEM_DEFAULT_NOT_HR', 'USER_ENTERED_JD_WEIGHTS')
          AND EXISTS (
              SELECT 1 FROM job_criteria
              WHERE configuration_id = criteria_configurations.id
                AND category = 'Technical skills'
                AND lower(trim(name)) IN (
                    'technical skills', 'skills', 'technologies', 'technology stack', 'tech stack'
                )
          )
    """))


def downgrade():
    # Downgrading code must not silently reactivate the invalid scores.
    pass

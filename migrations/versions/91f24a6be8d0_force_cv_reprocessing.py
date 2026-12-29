"""Persist explicit CV reprocessing requests across worker restarts."""

import sqlalchemy as sa
from alembic import op

revision = "91f24a6be8d0"
down_revision = "8b7e26f341cd"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("document_pipeline_stages", sa.Column(
        "force_reanalysis", sa.Boolean(), nullable=False, server_default=sa.false(),
    ))


def downgrade():
    op.drop_column("document_pipeline_stages", "force_reanalysis")

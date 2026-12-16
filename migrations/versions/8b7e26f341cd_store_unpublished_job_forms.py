"""Store unpublished job forms without creating vacancies."""

import sqlalchemy as sa
from alembic import op

revision = "8b7e26f341cd"
down_revision = "504a05e1f6b2"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "job_form_drafts",
        sa.Column("scope", sa.String(32), primary_key=True),
        sa.Column("vacancy_id", sa.Integer(), sa.ForeignKey("vacancies.id", ondelete="CASCADE")),
        sa.Column("payload", sa.JSON(), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
    )


def downgrade():
    op.drop_table("job_form_drafts")

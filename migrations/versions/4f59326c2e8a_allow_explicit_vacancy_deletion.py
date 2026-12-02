"""Allow approved criteria to be deleted with their explicitly selected vacancy."""

import sqlalchemy as sa
from alembic import op

revision = "4f59326c2e8a"
down_revision = "a9017c40b215"
branch_labels = None
depends_on = None


def _delete_guards(allow_vacancy_deletion):
    postgres = op.get_bind().dialect.name == "postgresql"
    guards = (
        ("criterion", "job_criteria", "config.id = OLD.configuration_id"),
        ("configuration", "criteria_configurations", "config.id = OLD.id"),
    )
    for kind, table, selector in guards:
        name = f"immutable_{kind}_delete"
        denial = (
            "EXISTS (SELECT 1 FROM criteria_configurations config "
            f"WHERE {selector} AND config.status != 'DRAFT'"
        )
        if allow_vacancy_deletion:
            denial += (
                " AND NOT EXISTS (SELECT 1 FROM vacancy_deletion_authorizations permission "
                "WHERE permission.vacancy_id = config.vacancy_id)"
            )
        denial += ")"
        if postgres:
            function = f"ats_guard_{kind}_delete"
            op.execute(f"DROP TRIGGER {name} ON {table}")
            op.execute(f"""
                CREATE OR REPLACE FUNCTION {function}() RETURNS trigger LANGUAGE plpgsql AS $$
                BEGIN
                    IF {denial} THEN
                        RAISE EXCEPTION 'Approved criteria are immutable';
                    END IF;
                    RETURN OLD;
                END;
                $$
            """)
            op.execute(f"""
                CREATE TRIGGER {name} BEFORE DELETE ON {table}
                FOR EACH ROW EXECUTE FUNCTION {function}()
            """)
        else:
            op.execute(f"DROP TRIGGER {name}")
            op.execute(f"""
                CREATE TRIGGER {name} BEFORE DELETE ON {table} WHEN {denial}
                BEGIN SELECT RAISE(ABORT, 'Approved criteria are immutable'); END
            """)


def upgrade():
    op.create_table(
        "vacancy_deletion_authorizations",
        sa.Column(
            "vacancy_id", sa.Integer(), sa.ForeignKey("vacancies.id", ondelete="CASCADE"),
            primary_key=True,
        ),
    )
    _delete_guards(allow_vacancy_deletion=True)


def downgrade():
    _delete_guards(allow_vacancy_deletion=False)
    op.drop_table("vacancy_deletion_authorizations")

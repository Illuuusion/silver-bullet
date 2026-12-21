"""Record wall-clock availability when Stage 10/11 artifacts become frozen."""

import sqlalchemy as sa
from alembic import op

revision = "0035_finalized_evidence_availability"
down_revision = "0034_decision_time_evaluation"
branch_labels = None
depends_on = None


def _lifecycle(parent: str, members: str, foreign_key: str) -> None:
    op.execute(f"""
        CREATE OR REPLACE FUNCTION enforce_{parent}_lifecycle() RETURNS trigger
        LANGUAGE plpgsql AS $$ BEGIN
            IF TG_OP = 'INSERT' AND NOT NEW.is_frozen AND NEW.available_at IS NULL
                THEN RETURN NEW; END IF;
            IF TG_OP = 'UPDATE' AND NOT OLD.is_frozen AND NEW.is_frozen
               AND OLD.available_at IS NULL AND NEW.available_at IS NULL
               AND (to_jsonb(NEW) - 'is_frozen' - 'available_at') =
                   (to_jsonb(OLD) - 'is_frozen' - 'available_at')
               AND (SELECT count(*) FROM {members} WHERE {foreign_key} = OLD.id)
                   = NEW.member_count
                THEN NEW.available_at := clock_timestamp(); RETURN NEW; END IF;
            RAISE EXCEPTION '{parent} is immutable';
        END $$
    """)


def _restore_lifecycle(parent: str, members: str, foreign_key: str) -> None:
    op.execute(f"""
        CREATE OR REPLACE FUNCTION enforce_{parent}_lifecycle() RETURNS trigger
        LANGUAGE plpgsql AS $$ BEGIN
            IF TG_OP = 'INSERT' AND NOT NEW.is_frozen THEN RETURN NEW; END IF;
            IF TG_OP = 'UPDATE' AND NOT OLD.is_frozen AND NEW.is_frozen
               AND (to_jsonb(NEW) - 'is_frozen') = (to_jsonb(OLD) - 'is_frozen')
               AND (SELECT count(*) FROM {members} WHERE {foreign_key} = OLD.id)
                   = NEW.member_count THEN RETURN NEW; END IF;
            RAISE EXCEPTION '{parent} is immutable';
        END $$
    """)


def upgrade() -> None:
    # No default and no backfill: transaction-start created_at cannot prove finalization.
    op.add_column(
        "comparable_performance_evidence", sa.Column("available_at", sa.DateTime(timezone=True))
    )
    op.add_column(
        "content_performance_associations", sa.Column("available_at", sa.DateTime(timezone=True))
    )
    _lifecycle("comparable_performance", "comparable_performance_evidence_members", "evidence_id")
    _lifecycle(
        "content_performance_association",
        "content_performance_association_members",
        "association_id",
    )
    op.create_index(
        "ix_comparable_performance_available",
        "comparable_performance_evidence",
        ["social_account_id", "available_at"],
    )
    op.create_index(
        "ix_content_performance_association_available",
        "content_performance_associations",
        ["social_account_id", "available_at"],
    )


def downgrade() -> None:
    connection = op.get_bind()
    for table in ("comparable_performance_evidence", "content_performance_associations"):
        if connection.scalar(
            sa.text(f"SELECT EXISTS (SELECT 1 FROM {table} WHERE available_at IS NOT NULL)")
        ):
            raise RuntimeError("cannot downgrade: finalized artifact availability exists")
    op.drop_index(
        "ix_content_performance_association_available",
        table_name="content_performance_associations",
    )
    op.drop_index(
        "ix_comparable_performance_available", table_name="comparable_performance_evidence"
    )
    _restore_lifecycle(
        "comparable_performance", "comparable_performance_evidence_members", "evidence_id"
    )
    _restore_lifecycle(
        "content_performance_association",
        "content_performance_association_members",
        "association_id",
    )
    op.drop_column("content_performance_associations", "available_at")
    op.drop_column("comparable_performance_evidence", "available_at")

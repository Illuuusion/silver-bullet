"""Decision-linked editable briefs without experiment identity."""

import sqlalchemy as sa
from alembic import op

revision = "0052_decision_briefs"
down_revision = "0051"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.alter_column("content_briefs", "source_creator_profile_baseline_id", nullable=True)
    op.add_column("content_briefs", sa.Column("source_decision_id", sa.Uuid(), nullable=True))
    op.add_column(
        "content_briefs", sa.Column("version", sa.Integer(), server_default="1", nullable=False)
    )
    op.create_foreign_key(
        "content_brief_decision_fk",
        "content_briefs",
        "decisions",
        ["source_decision_id"],
        ["decision_id"],
        ondelete="RESTRICT",
    )
    op.create_unique_constraint("content_brief_decision", "content_briefs", ["source_decision_id"])
    op.create_check_constraint(
        "content_brief_source",
        "content_briefs",
        "source_creator_profile_baseline_id IS NOT NULL OR source_decision_id IS NOT NULL",
    )
    op.create_check_constraint("content_brief_version", "content_briefs", "version > 0")
    op.execute("""
    CREATE FUNCTION protect_content_brief_decision() RETURNS trigger LANGUAGE plpgsql AS $$
    BEGIN
      IF TG_OP = 'UPDATE' AND (NEW.source_decision_id, NEW.creator_id,
        NEW.source_creator_profile_baseline_id) IS DISTINCT FROM
        (OLD.source_decision_id, OLD.creator_id, OLD.source_creator_profile_baseline_id)
      THEN RAISE EXCEPTION 'brief provenance is immutable'; END IF;
      IF NEW.source_decision_id IS NOT NULL AND NOT EXISTS (
        SELECT 1 FROM decisions WHERE decision_id = NEW.source_decision_id
          AND creator_id = NEW.creator_id AND status = 'generic_ideation'
      ) THEN RAISE EXCEPTION 'invalid brief Decision owner or mode'; END IF;
      RETURN NEW;
    END $$;
    CREATE TRIGGER content_brief_decision_guard BEFORE INSERT OR UPDATE ON content_briefs
      FOR EACH ROW EXECUTE FUNCTION protect_content_brief_decision();
    """)


def downgrade() -> None:
    op.execute("""
    DO $$ BEGIN IF EXISTS (SELECT 1 FROM content_briefs WHERE source_decision_id IS NOT NULL)
      THEN RAISE EXCEPTION 'Decision briefs must be retained'; END IF; END $$;
    DROP TRIGGER content_brief_decision_guard ON content_briefs;
    DROP FUNCTION protect_content_brief_decision();
    """)
    for name in ("content_brief_source", "content_brief_version"):
        op.drop_constraint(op.f(f"ck_content_briefs_{name}"), "content_briefs", type_="check")
    for name in (
        "content_brief_decision",
        "content_brief_decision_fk",
    ):
        op.drop_constraint(name, "content_briefs")
    op.drop_column("content_briefs", "version")
    op.drop_column("content_briefs", "source_decision_id")
    op.alter_column("content_briefs", "source_creator_profile_baseline_id", nullable=False)

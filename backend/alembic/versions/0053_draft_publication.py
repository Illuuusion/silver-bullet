"""Explicit immutable generic-draft publication linkage, without historical backfill."""

import sqlalchemy as sa
from alembic import op

revision = "0053_draft_publication"
down_revision = "0052_decision_briefs"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "content_briefs", sa.Column("publication_confirmed_at", sa.DateTime(timezone=True))
    )
    op.create_index(
        "decision_brief_publication",
        "content_briefs",
        ["published_content_item_id"],
        unique=True,
        postgresql_where=sa.text("source_decision_id IS NOT NULL"),
    )
    op.execute("""
    CREATE FUNCTION guard_draft_publication() RETURNS trigger LANGUAGE plpgsql AS $$
    DECLARE account uuid;
    BEGIN
      IF TG_OP = 'DELETE' THEN
        IF OLD.source_decision_id IS NOT NULL AND OLD.published_content_item_id IS NOT NULL
        THEN RAISE EXCEPTION 'published Decision draft is immutable'; END IF;
        RETURN OLD;
      END IF;
      IF TG_OP = 'UPDATE' AND OLD.source_decision_id IS NOT NULL AND
        OLD.published_content_item_id IS NOT NULL AND NEW IS DISTINCT FROM OLD
      THEN RAISE EXCEPTION 'published Decision draft is immutable'; END IF;
      IF NEW.source_decision_id IS NOT NULL AND NOT (
        (NEW.status = 'published' AND NEW.published_content_item_id IS NOT NULL
          AND NEW.publication_confirmed_at IS NOT NULL) OR
        (NEW.status <> 'published' AND NEW.published_content_item_id IS NULL
          AND NEW.publication_confirmed_at IS NULL))
      THEN RAISE EXCEPTION 'draft publication requires confirmation'; END IF;
      IF NEW.published_content_item_id IS NOT NULL AND
        (TG_OP = 'INSERT' OR NEW.published_content_item_id IS DISTINCT FROM
          OLD.published_content_item_id)
      THEN
        PERFORM 1 FROM content_items WHERE id = NEW.published_content_item_id FOR UPDATE;
        IF EXISTS (SELECT 1 FROM content_briefs b
          WHERE b.published_content_item_id = NEW.published_content_item_id AND b.id <> NEW.id
          AND (b.source_decision_id IS NOT NULL OR NEW.source_decision_id IS NOT NULL))
        THEN RAISE EXCEPTION 'publication already linked to a draft'; END IF;
        IF NEW.source_decision_id IS NOT NULL THEN
          SELECT social_account_id INTO account FROM decisions
            WHERE decision_id = NEW.source_decision_id AND creator_id = NEW.creator_id;
          IF NOT EXISTS (SELECT 1 FROM content_items c
            JOIN social_accounts a ON a.id = c.social_account_id
            WHERE c.id = NEW.published_content_item_id AND a.creator_id = NEW.creator_id
            AND c.social_account_id = account AND c.platform = 'instagram'
            AND a.platform = c.platform AND c.kind = 'short_video'
            AND c.published_at IS NOT NULL AND c.published_at <= clock_timestamp())
          THEN RAISE EXCEPTION 'draft publication scope mismatch'; END IF;
          IF EXISTS (SELECT 1 FROM decision_trial_publications
            WHERE content_item_id = NEW.published_content_item_id)
          THEN RAISE EXCEPTION 'publication already linked to a trial'; END IF;
        END IF;
      END IF;
      RETURN NEW;
    END $$;
    CREATE TRIGGER draft_publication_guard BEFORE INSERT OR UPDATE OR DELETE ON content_briefs
      FOR EACH ROW EXECUTE FUNCTION guard_draft_publication();
    CREATE FUNCTION guard_trial_draft_publication() RETURNS trigger LANGUAGE plpgsql AS $$
    BEGIN
      PERFORM 1 FROM content_items WHERE id = NEW.content_item_id FOR UPDATE;
      IF EXISTS (SELECT 1 FROM content_briefs WHERE source_decision_id IS NOT NULL
        AND published_content_item_id = NEW.content_item_id)
      THEN RAISE EXCEPTION 'publication already linked to a generic draft'; END IF;
      RETURN NEW;
    END $$;
    CREATE TRIGGER trial_draft_publication_guard BEFORE INSERT ON decision_trial_publications
      FOR EACH ROW EXECUTE FUNCTION guard_trial_draft_publication();
    CREATE FUNCTION guard_linked_publication_identity() RETURNS trigger LANGUAGE plpgsql AS $$
    BEGIN
      IF (NEW.social_account_id, NEW.platform, NEW.external_content_id, NEW.kind, NEW.published_at)
        IS DISTINCT FROM (OLD.social_account_id, OLD.platform, OLD.external_content_id,
          OLD.kind, OLD.published_at)
        AND EXISTS (SELECT 1 FROM content_briefs WHERE source_decision_id IS NOT NULL
          AND published_content_item_id = OLD.id)
      THEN RAISE EXCEPTION 'linked publication identity is immutable'; END IF;
      RETURN NEW;
    END $$;
    CREATE TRIGGER linked_publication_identity_guard BEFORE UPDATE ON content_items
      FOR EACH ROW EXECUTE FUNCTION guard_linked_publication_identity();
    """)


def downgrade() -> None:
    op.execute("""
    DO $$ BEGIN IF EXISTS (SELECT 1 FROM content_briefs WHERE publication_confirmed_at IS NOT NULL)
      THEN RAISE EXCEPTION 'confirmed draft links must be retained'; END IF; END $$;
    DROP TRIGGER linked_publication_identity_guard ON content_items;
    DROP FUNCTION guard_linked_publication_identity();
    DROP TRIGGER trial_draft_publication_guard ON decision_trial_publications;
    DROP FUNCTION guard_trial_draft_publication();
    DROP TRIGGER draft_publication_guard ON content_briefs;
    DROP FUNCTION guard_draft_publication();
    """)
    op.drop_index("decision_brief_publication", table_name="content_briefs")
    op.drop_column("content_briefs", "publication_confirmed_at")

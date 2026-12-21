"""Account-scoped Studio and workspace preference, preserving all existing identities.

Revision ID: 0061
Revises: 0060
"""

import sqlalchemy as sa
from alembic import op

revision = "0061"
down_revision = "0060"
branch_labels = None
depends_on = None

LEGACY_TABLES = (
    "creator_profile_baselines",
    "creator_feature_performance_patterns",
    "content_briefs",
    "content_brief_outcome_snapshots",
    "content_brief_outcome_learnings",
    "creator_strategy_proposals",
    "strategy_drafts",
)


def upgrade() -> None:
    op.execute("""DO $$ BEGIN
        IF EXISTS (SELECT 1 FROM reel_profiles p JOIN content_items c ON c.id=p.content_id
            JOIN social_accounts a ON a.id=c.social_account_id WHERE a.creator_id<>p.creator_id)
        OR EXISTS (SELECT 1 FROM studio_script_revisions r JOIN studio_notes n ON n.id=r.note_id
                   WHERE r.creator_id<>n.creator_id) THEN
            RAISE EXCEPTION 'Inconsistent historical Studio ownership; reviewed mapping required';
        END IF;
    END $$""")
    # Never guess which of several accounts owns an old unscoped note.
    op.execute("""DO $$ BEGIN
        IF EXISTS (SELECT 1 FROM studio_notes n JOIN social_accounts a
            ON a.creator_id=n.creator_id GROUP BY n.id HAVING count(*) > 1) THEN
            RAISE EXCEPTION 'Ambiguous Studio ownership; explicit reviewed mapping required';
        END IF;
    END $$""")
    op.add_column(
        "social_accounts",
        sa.Column(
            "identifier_namespace",
            sa.String(64),
            nullable=False,
            server_default="instagram-graph-user",
        ),
    )
    # Only an already linked, namespaced authorization proves which resource
    # namespace an old ID came from. Do not relabel old subject-only fixtures.
    op.execute("""UPDATE social_accounts a SET identifier_namespace='legacy-unverified'
        WHERE NOT EXISTS (SELECT 1 FROM social_connections c
            WHERE c.social_account_id=a.id AND c.creator_id=a.creator_id
              AND c.provider=a.platform AND c.provider_issuer IS NOT NULL
              AND c.provider_subject_id IS NOT NULL)""")
    op.create_unique_constraint(
        "account_namespaced_identity",
        "social_accounts",
        ["platform", "identifier_namespace", "external_account_id"],
    )
    op.create_unique_constraint("account_workspace", "social_accounts", ["id", "creator_id"])
    # Sidecar ownership preserves immutable legacy artifact bytes and IDs.
    op.create_table(
        "legacy_artifact_accounts",
        sa.Column("artifact_kind", sa.String(64), primary_key=True),
        sa.Column("artifact_id", sa.Uuid(), primary_key=True),
        sa.Column(
            "social_account_id", sa.Uuid(), sa.ForeignKey("social_accounts.id"), nullable=False
        ),
    )
    for table in LEGACY_TABLES:
        op.execute(f"""DO $$ BEGIN
            IF EXISTS (SELECT 1 FROM {table} r JOIN social_accounts a ON a.creator_id=r.creator_id
                GROUP BY r.id HAVING count(*) > 1) THEN
                RAISE EXCEPTION 'Ambiguous legacy ownership; explicit reviewed mapping required';
            END IF; END $$""")
        op.execute(f"""INSERT INTO legacy_artifact_accounts
            SELECT '{table}', r.id, a.id FROM {table} r
            JOIN social_accounts a ON a.creator_id=r.creator_id""")
    op.execute("""CREATE TRIGGER legacy_account_immutable BEFORE UPDATE OR DELETE
        ON legacy_artifact_accounts FOR EACH ROW EXECUTE FUNCTION studio_immutable()""")
    for table in ("studio_notes", "studio_jobs"):
        op.add_column(table, sa.Column("social_account_id", sa.Uuid()))
        op.create_foreign_key(
            f"{table}_account_workspace",
            table,
            "social_accounts",
            ["social_account_id", "creator_id"],
            ["id", "creator_id"],
        )
        op.create_index(f"ix_{table}_social_account_id", table, ["social_account_id"])
    op.execute("""UPDATE studio_notes n SET social_account_id=a.id FROM social_accounts a
        WHERE a.creator_id=n.creator_id""")
    op.execute("""UPDATE studio_jobs j SET social_account_id=c.social_account_id
        FROM content_items c WHERE j.kind='profile' AND c.id=j.target_id""")
    op.execute("""UPDATE studio_jobs j SET social_account_id=n.social_account_id
        FROM studio_notes n WHERE j.kind='script' AND n.id=j.target_id""")
    op.create_table(
        "workspace_account_preferences",
        sa.Column("user_id", sa.Uuid(), sa.ForeignKey("users.id"), primary_key=True),
        sa.Column(
            "social_account_id", sa.Uuid(), sa.ForeignKey("social_accounts.id"), nullable=False
        ),
    )
    # NULL remains solely for pre-connection legacy Studio records. Once an
    # account exists new commands must have an explicit scope. Ownership cannot move.
    op.execute("""CREATE FUNCTION studio_account_guard() RETURNS trigger LANGUAGE plpgsql AS $$
    BEGIN
        IF TG_OP='UPDATE' AND OLD.social_account_id IS NOT NULL AND
            NEW.social_account_id IS DISTINCT FROM OLD.social_account_id THEN
            RAISE EXCEPTION 'Studio account is immutable';
        END IF;
        IF NEW.social_account_id IS NULL AND EXISTS
            (SELECT 1 FROM social_accounts WHERE creator_id=NEW.creator_id) THEN
            RAISE EXCEPTION 'Studio account required';
        END IF;
        IF TG_TABLE_NAME='studio_jobs' THEN
          IF NEW.social_account_id IS DISTINCT FROM
            (CASE WHEN NEW.kind='script' THEN
                (SELECT social_account_id FROM studio_notes WHERE id=NEW.target_id)
            ELSE (SELECT social_account_id FROM content_items WHERE id=NEW.target_id) END) THEN
            RAISE EXCEPTION 'Studio target account mismatch';
          END IF;
        END IF;
        RETURN NEW;
    END $$""")
    for table in ("studio_notes", "studio_jobs"):
        op.execute(
            f"CREATE TRIGGER studio_account_guard BEFORE INSERT OR UPDATE ON {table} "
            "FOR EACH ROW EXECUTE FUNCTION studio_account_guard()"
        )
    op.execute("""CREATE FUNCTION social_account_identity_guard() RETURNS trigger
        LANGUAGE plpgsql AS $$
    BEGIN
        IF (NEW.creator_id,NEW.platform,NEW.identifier_namespace,NEW.external_account_id)
            IS DISTINCT FROM (OLD.creator_id,OLD.platform,OLD.identifier_namespace,
                              OLD.external_account_id)
        THEN RAISE EXCEPTION 'Social account ownership and identity are immutable'; END IF;
        RETURN NEW;
    END $$""")
    op.execute("""CREATE TRIGGER social_account_identity_guard BEFORE UPDATE ON social_accounts
        FOR EACH ROW EXECUTE FUNCTION social_account_identity_guard()""")
    op.execute("""CREATE FUNCTION studio_result_scope_guard() RETURNS trigger LANGUAGE plpgsql AS $$
    DECLARE job studio_jobs; target_account uuid;
    BEGIN
        SELECT * INTO job FROM studio_jobs WHERE id=NEW.job_id;
        IF job.id IS NULL OR job.creator_id <> NEW.creator_id THEN
            RAISE EXCEPTION 'Studio result owner mismatch';
        END IF;
        IF TG_TABLE_NAME='reel_profiles' THEN
            SELECT social_account_id INTO target_account FROM content_items WHERE id=NEW.content_id;
            IF job.kind <> 'profile' OR job.target_id <> NEW.content_id THEN
                RAISE EXCEPTION 'Studio result target mismatch';
            END IF;
        ELSE
            SELECT social_account_id INTO target_account FROM studio_notes WHERE id=NEW.note_id;
            IF job.kind <> 'script' OR job.target_id <> NEW.note_id OR
                (NEW.parent_id IS NOT NULL AND NOT EXISTS
                 (SELECT 1 FROM studio_script_revisions
                  WHERE id=NEW.parent_id AND note_id=NEW.note_id))
            THEN RAISE EXCEPTION 'Studio revision target mismatch'; END IF;
        END IF;
        IF job.social_account_id IS DISTINCT FROM target_account THEN
            RAISE EXCEPTION 'Studio result account mismatch';
        END IF;
        RETURN NEW;
    END $$""")
    for table in ("reel_profiles", "studio_script_revisions"):
        op.execute(
            f"CREATE TRIGGER studio_result_scope_guard BEFORE INSERT ON {table} "
            "FOR EACH ROW EXECUTE FUNCTION studio_result_scope_guard()"
        )


def downgrade() -> None:
    op.execute("""DO $$ BEGIN
        IF EXISTS (SELECT 1 FROM social_accounts GROUP BY creator_id HAVING count(*) > 1)
        OR EXISTS (SELECT 1 FROM social_accounts
                   WHERE identifier_namespace <> 'instagram-graph-user') THEN
            RAISE EXCEPTION 'Multi-account ownership requires verified backup restore';
        END IF;
    END $$""")
    for table in ("reel_profiles", "studio_script_revisions"):
        op.execute(f"DROP TRIGGER studio_result_scope_guard ON {table}")
    op.execute("DROP FUNCTION studio_result_scope_guard()")
    op.execute("DROP TRIGGER social_account_identity_guard ON social_accounts")
    op.execute("DROP FUNCTION social_account_identity_guard()")
    for table in ("studio_jobs", "studio_notes"):
        op.execute(f"DROP TRIGGER studio_account_guard ON {table}")
        op.drop_index(f"ix_{table}_social_account_id", table_name=table)
        op.drop_constraint(f"{table}_account_workspace", table, type_="foreignkey")
        op.drop_column(table, "social_account_id")
    op.execute("DROP FUNCTION studio_account_guard()")
    op.drop_table("workspace_account_preferences")
    op.drop_table("legacy_artifact_accounts")
    op.drop_constraint("account_workspace", "social_accounts", type_="unique")
    op.drop_constraint("account_namespaced_identity", "social_accounts", type_="unique")
    op.drop_column("social_accounts", "identifier_namespace")

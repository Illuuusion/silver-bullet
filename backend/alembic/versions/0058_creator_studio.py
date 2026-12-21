"""Add local Creator Studio without changing historical application artifacts.

Revision ID: 0058
Revises: 0057
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "0058"
down_revision = "0057"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "studio_notes",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("creator_id", sa.Uuid(), sa.ForeignKey("creators.id"), nullable=False),
        sa.Column("note", sa.String(6000), nullable=False),
        sa.Column("language", sa.String(2), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.CheckConstraint("version > 0 AND language IN ('ru', 'en')", name="studio_note_fields"),
    )
    op.create_index("ix_studio_notes_creator_id", "studio_notes", ["creator_id"])
    op.create_table(
        "studio_jobs",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("creator_id", sa.Uuid(), sa.ForeignKey("creators.id"), nullable=False),
        sa.Column("user_id", sa.Uuid(), sa.ForeignKey("users.id"), nullable=False),
        sa.Column("session_id", sa.Uuid(), sa.ForeignKey("user_sessions.id"), nullable=False),
        sa.Column("command_id", sa.Uuid(), nullable=False),
        sa.Column("kind", sa.String(16), nullable=False),
        sa.Column("target_id", sa.Uuid(), nullable=False),
        sa.Column("state", sa.String(16), nullable=False),
        sa.Column("error", sa.String(64)),
        sa.Column("request", JSONB(), nullable=False),
        sa.Column("result_id", sa.Uuid()),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.UniqueConstraint("creator_id", "command_id", name="studio_command"),
        sa.CheckConstraint("kind IN ('profile', 'script')", name="studio_job_kind"),
        sa.CheckConstraint(
            "state IN ('queued', 'processing', 'completed', 'partial', "
            "'metadata_only', 'failed', 'canceled')",
            name="studio_job_state",
        ),
    )
    op.create_index("studio_job_queue", "studio_jobs", ["state", "created_at"])
    op.create_table(
        "reel_profiles",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("creator_id", sa.Uuid(), sa.ForeignKey("creators.id"), nullable=False),
        sa.Column("content_id", sa.Uuid(), sa.ForeignKey("content_items.id"), nullable=False),
        sa.Column(
            "job_id", sa.Uuid(), sa.ForeignKey("studio_jobs.id"), nullable=False, unique=True
        ),
        sa.Column("source_token", sa.String(64), nullable=False),
        sa.Column("readiness", sa.String(16), nullable=False),
        sa.Column("profile", JSONB(), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
    )
    op.create_index("ix_reel_profiles_creator_id", "reel_profiles", ["creator_id"])
    op.create_index("ix_reel_profiles_content_id", "reel_profiles", ["content_id"])
    op.create_table(
        "studio_script_revisions",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("creator_id", sa.Uuid(), sa.ForeignKey("creators.id"), nullable=False),
        sa.Column("note_id", sa.Uuid(), sa.ForeignKey("studio_notes.id"), nullable=False),
        sa.Column(
            "job_id", sa.Uuid(), sa.ForeignKey("studio_jobs.id"), nullable=False, unique=True
        ),
        sa.Column("parent_id", sa.Uuid(), sa.ForeignKey("studio_script_revisions.id")),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("script", JSONB(), nullable=False),
        sa.Column("context", JSONB(), nullable=False),
        sa.Column("provenance", JSONB(), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.UniqueConstraint("note_id", "version", name="studio_revision_version"),
    )
    op.create_index(
        "ix_studio_script_revisions_creator_id", "studio_script_revisions", ["creator_id"]
    )
    op.execute("""CREATE FUNCTION studio_immutable() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN RAISE EXCEPTION 'Studio artifact is immutable'; END $$""")
    for table in ("reel_profiles", "studio_script_revisions"):
        op.execute(
            f"CREATE TRIGGER studio_immutable BEFORE UPDATE OR DELETE ON {table} "
            "FOR EACH ROW EXECUTE FUNCTION studio_immutable()"
        )


def downgrade() -> None:
    for table in ("studio_script_revisions", "reel_profiles", "studio_jobs", "studio_notes"):
        op.drop_table(table)
    op.execute("DROP FUNCTION studio_immutable()")

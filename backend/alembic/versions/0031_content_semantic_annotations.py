"""Immutable evidence-backed semantic annotations of exact representations."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "0031_content_semantic_annotations"
down_revision = "0030_content_datasets"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "content_semantic_annotations",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column(
            "representation_id",
            sa.Uuid(),
            sa.ForeignKey("content_representations.id"),
            nullable=False,
        ),
        sa.Column("representation_fingerprint", sa.String(64), nullable=False),
        sa.Column("annotation_schema_version", sa.Integer(), nullable=False),
        sa.Column("provider", sa.String(80), nullable=False),
        sa.Column("model", sa.String(160), nullable=False),
        sa.Column("runtime_version", sa.String(160), nullable=False),
        sa.Column("prompt_template_version", sa.Integer(), nullable=False),
        sa.Column("config_version", sa.String(80), nullable=False),
        sa.Column("input_fingerprint", sa.String(64), nullable=False),
        sa.Column("identity_sha256", sa.String(64), nullable=False),
        sa.Column("output_fingerprint", sa.String(64), nullable=False),
        sa.Column("status", sa.String(32), nullable=False),
        sa.Column("payload", JSONB(), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.UniqueConstraint("identity_sha256", name="content_semantic_annotation_identity"),
        sa.CheckConstraint("annotation_schema_version > 0", name="semantic_annotation_schema"),
        sa.CheckConstraint(
            "status IN ('completed', 'insufficient_evidence')", name="semantic_annotation_status"
        ),
        sa.CheckConstraint(
            "octet_length(payload::text) <= 4096", name="semantic_annotation_payload_size"
        ),
    )
    op.create_index(
        "ix_content_semantic_annotations_representation_id",
        "content_semantic_annotations",
        ["representation_id"],
    )
    op.execute("""
        CREATE FUNCTION reject_content_semantic_annotation_mutation() RETURNS trigger
        LANGUAGE plpgsql AS $$ BEGIN
            RAISE EXCEPTION 'content semantic annotations are immutable';
        END $$
    """)
    op.execute("""
        CREATE TRIGGER content_semantic_annotations_immutable
        BEFORE UPDATE OR DELETE ON content_semantic_annotations
        FOR EACH ROW EXECUTE FUNCTION reject_content_semantic_annotation_mutation()
    """)


def downgrade() -> None:
    if op.get_bind().scalar(sa.text("SELECT EXISTS (SELECT 1 FROM content_semantic_annotations)")):
        raise RuntimeError("cannot downgrade while content semantic annotations exist")
    op.drop_index("ix_content_semantic_annotations_representation_id")
    op.drop_table("content_semantic_annotations")
    op.execute("DROP FUNCTION reject_content_semantic_annotation_mutation()")

"""Frozen ContentRepresentation dataset snapshots and exact members."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "0030_content_datasets"
down_revision = "0029_content_representation"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "content_datasets",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("fingerprint", sa.String(64), nullable=False),
        sa.Column("schema_version", sa.Integer(), nullable=False),
        sa.Column("definition_version", sa.Integer(), nullable=False),
        sa.Column("representation_version", sa.Integer(), nullable=False),
        sa.Column("row_schema_version", sa.Integer(), nullable=False),
        sa.Column("split_policy_version", sa.Integer(), nullable=False),
        sa.Column("definition", JSONB(), nullable=False),
        sa.Column("member_count", sa.Integer(), nullable=False),
        sa.Column("is_frozen", sa.Boolean(), server_default=sa.text("false"), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.UniqueConstraint("fingerprint", name="content_dataset_fingerprint"),
        sa.CheckConstraint(
            "schema_version = 1 AND definition_version > 0 AND representation_version = 1 "
            "AND row_schema_version = 1 AND split_policy_version > 0",
            name="content_dataset_versions",
        ),
        sa.CheckConstraint("member_count > 0", name="content_dataset_nonempty"),
    )
    op.create_table(
        "content_dataset_members",
        sa.Column("dataset_id", sa.Uuid(), sa.ForeignKey("content_datasets.id"), primary_key=True),
        sa.Column(
            "representation_id",
            sa.Uuid(),
            sa.ForeignKey("content_representations.id"),
            primary_key=True,
        ),
        sa.Column("ordinal", sa.Integer(), nullable=False),
        sa.Column("split", sa.String(16), nullable=False),
        sa.Column("row_sha256", sa.String(64), nullable=False),
        sa.UniqueConstraint(
            "dataset_id", "representation_id", name="content_dataset_member_identity"
        ),
        sa.UniqueConstraint("dataset_id", "ordinal", name="content_dataset_member_order"),
        sa.CheckConstraint("ordinal >= 0", name="content_dataset_member_ordinal"),
        sa.CheckConstraint(
            "split IN ('train', 'validation', 'test')", name="content_dataset_member_split"
        ),
    )
    op.execute(
        """
        CREATE FUNCTION enforce_content_dataset_lifecycle() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            IF TG_OP = 'INSERT' THEN
                IF NEW.is_frozen THEN
                    RAISE EXCEPTION 'content dataset must start unfrozen';
                END IF;
                RETURN NEW;
            END IF;
            IF TG_OP = 'UPDATE' AND NOT OLD.is_frozen AND NEW.is_frozen
               AND (to_jsonb(NEW) - 'is_frozen') = (to_jsonb(OLD) - 'is_frozen')
               AND (SELECT count(*) FROM content_dataset_members
                    WHERE dataset_id = OLD.id) = NEW.member_count THEN
                RETURN NEW;
            END IF;
            RAISE EXCEPTION 'content dataset snapshots are immutable';
        END $$
        """
    )
    op.execute(
        "CREATE TRIGGER content_datasets_immutable "
        "BEFORE INSERT OR UPDATE OR DELETE ON content_datasets "
        "FOR EACH ROW EXECUTE FUNCTION enforce_content_dataset_lifecycle()"
    )
    op.execute(
        """
        CREATE FUNCTION enforce_content_dataset_membership() RETURNS trigger
        LANGUAGE plpgsql AS $$
        DECLARE frozen boolean;
        BEGIN
            IF TG_OP = 'INSERT' THEN
                SELECT is_frozen INTO frozen FROM content_datasets
                WHERE id = NEW.dataset_id FOR UPDATE;
                IF frozen IS FALSE THEN
                    RETURN NEW;
                END IF;
            END IF;
            RAISE EXCEPTION 'content dataset membership is immutable';
        END $$
        """
    )
    op.execute(
        "CREATE TRIGGER content_dataset_members_immutable "
        "BEFORE INSERT OR UPDATE OR DELETE ON content_dataset_members "
        "FOR EACH ROW EXECUTE FUNCTION enforce_content_dataset_membership()"
    )


def downgrade() -> None:
    bind = op.get_bind()
    if bind.scalar(sa.text("SELECT EXISTS (SELECT 1 FROM content_datasets)")):
        raise RuntimeError("cannot downgrade while content datasets exist")
    op.drop_table("content_dataset_members")
    op.drop_table("content_datasets")
    op.execute("DROP FUNCTION enforce_content_dataset_membership()")
    op.execute("DROP FUNCTION enforce_content_dataset_lifecycle()")

"""Workspace-owned manual Instagram/TikTok bookmarks. No backfill or provider data.

Revision ID: 0064
Revises: 0063
"""

from alembic import op

revision = "0064"
down_revision = "0063"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""CREATE TABLE saved_trends (
        id uuid PRIMARY KEY, creator_id uuid NOT NULL REFERENCES creators(id) ON DELETE CASCADE,
        platform varchar(16) NOT NULL CONSTRAINT saved_trends_platform
            CHECK (platform IN ('instagram','tiktok')),
        publication_id varchar(64) NOT NULL, original_url varchar(2048) NOT NULL,
        canonical_url varchar(2048) NOT NULL,
        category varchar(16) NOT NULL CONSTRAINT saved_trends_category CHECK
            (category IN ('study','work','humor','lifestyle','creativity','other')),
        topic varchar(120) NOT NULL,
        hashtags jsonb NOT NULL CONSTRAINT saved_trends_hashtags
            CHECK (jsonb_typeof(hashtags)='array'),
        description varchar(1500) NOT NULL, technique varchar(500) NOT NULL,
        version integer NOT NULL CONSTRAINT saved_trends_version CHECK (version>=1),
        created_at timestamptz NOT NULL, updated_at timestamptz NOT NULL,
        CONSTRAINT saved_trends_publication UNIQUE(creator_id,platform,publication_id)
    )""")
    op.execute("CREATE INDEX saved_trends_workspace_date ON saved_trends(creator_id,created_at,id)")


def downgrade() -> None:
    op.execute("DROP TABLE saved_trends")

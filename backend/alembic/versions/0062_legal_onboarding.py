"""Версии юридических документов и минимальные подтверждения; без backfill.

Revision ID: 0062
Revises: 0061
"""

from alembic import op

revision = "0062"
down_revision = "0061"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""CREATE TABLE legal_documents (
        document_id varchar(64) NOT NULL, version varchar(64) NOT NULL,
        language varchar(2) NOT NULL CHECK (language IN ('ru','en')),
        kind varchar(32) NOT NULL CHECK (kind IN ('agreement','privacy','consent')),
        title text NOT NULL, content text NOT NULL,
        sha256 varchar(64) NOT NULL CHECK (
            sha256 = encode(sha256(convert_to(content, 'UTF8')), 'hex')),
        effective_at timestamptz,
        status varchar(16) NOT NULL DEFAULT 'draft'
            CHECK (status IN ('draft','approved','active','retired')),
        PRIMARY KEY (document_id, version, language),
        CHECK (status='draft' OR (effective_at IS NOT NULL
            AND content NOT LIKE '%TODO%' AND content NOT LIKE '%[DRAFT]%'))
    )""")
    op.execute("""CREATE UNIQUE INDEX legal_one_active_document
        ON legal_documents(document_id, language) WHERE status='active'""")
    op.execute("""CREATE UNIQUE INDEX legal_one_active_required_kind
        ON legal_documents(kind, language) WHERE status='active' AND kind<>'consent'""")
    op.execute("""CREATE TABLE legal_evidence (
        id uuid PRIMARY KEY, user_id uuid NOT NULL REFERENCES users(id) ON DELETE RESTRICT,
        document_id varchar(64) NOT NULL, version varchar(64) NOT NULL,
        language varchar(2) NOT NULL,
        action varchar(16) NOT NULL CHECK (action IN
            ('accepted','acknowledged','granted','withdrawn')),
        method varchar(32) NOT NULL CHECK (method IN
            ('email_confirmation','account_confirmation','account_consent')),
        occurred_at timestamptz NOT NULL DEFAULT clock_timestamp(),
        FOREIGN KEY (document_id,version,language)
            REFERENCES legal_documents(document_id,version,language) ON DELETE RESTRICT
    )""")
    op.execute("""CREATE INDEX legal_evidence_user_history
        ON legal_evidence(user_id, document_id, occurred_at DESC)""")
    op.execute("""CREATE UNIQUE INDEX legal_evidence_confirmation_once
        ON legal_evidence(user_id,document_id,version,language,action)
        WHERE action IN ('accepted','acknowledged')""")
    op.execute("""CREATE FUNCTION legal_document_guard() RETURNS trigger LANGUAGE plpgsql AS $$
    BEGIN
        PERFORM pg_advisory_xact_lock(537526111062026);
        IF TG_OP='DELETE' THEN RAISE EXCEPTION 'Legal versions cannot be deleted'; END IF;
        IF TG_OP='INSERT' THEN
            IF NEW.status<>'draft' THEN RAISE EXCEPTION 'Start with draft'; END IF;
            RETURN NEW;
        END IF;
        IF (to_jsonb(NEW)-'status') IS DISTINCT FROM (to_jsonb(OLD)-'status') THEN
            RAISE EXCEPTION 'Legal content is immutable; allocate a new version';
        END IF;
        IF NEW.status=OLD.status OR (OLD.status,NEW.status) IN (
            ('draft','approved'),('approved','active'),('active','retired'),('approved','retired')
        ) THEN RETURN NEW; END IF;
        RAISE EXCEPTION 'Invalid legal status transition';
    END $$""")
    op.execute("""CREATE TRIGGER legal_document_immutable BEFORE INSERT OR UPDATE OR DELETE
        ON legal_documents FOR EACH ROW EXECUTE FUNCTION legal_document_guard()""")
    op.execute("""CREATE FUNCTION legal_evidence_guard() RETURNS trigger LANGUAGE plpgsql AS $$
    DECLARE doc legal_documents;
    BEGIN
        IF TG_OP='UPDATE' THEN RAISE EXCEPTION 'Legal evidence is append-only'; END IF;
        SELECT * INTO doc FROM legal_documents WHERE document_id=NEW.document_id
            AND version=NEW.version AND language=NEW.language FOR SHARE;
        IF NOT FOUND OR (NEW.action<>'withdrawn' AND
            (doc.status<>'active' OR doc.effective_at>clock_timestamp())) OR NOT (
            (doc.kind='agreement' AND NEW.action='accepted') OR
            (doc.kind='privacy' AND NEW.action='acknowledged') OR
            (doc.kind='consent' AND NEW.action IN ('granted','withdrawn'))
        ) THEN RAISE EXCEPTION 'Invalid legal evidence'; END IF;
        NEW.occurred_at := clock_timestamp();
        RETURN NEW;
    END $$""")
    op.execute("""CREATE TRIGGER legal_evidence_append BEFORE INSERT OR UPDATE
        ON legal_evidence FOR EACH ROW EXECUTE FUNCTION legal_evidence_guard()""")


def downgrade() -> None:
    op.execute("""DO $$ BEGIN
        IF EXISTS (SELECT 1 FROM legal_evidence) OR EXISTS (SELECT 1 FROM legal_documents)
        THEN RAISE EXCEPTION 'Cannot downgrade populated legal history'; END IF;
    END $$""")
    op.execute("DROP TABLE legal_evidence")
    op.execute("DROP TABLE legal_documents")
    op.execute("DROP FUNCTION legal_evidence_guard()")
    op.execute("DROP FUNCTION legal_document_guard()")

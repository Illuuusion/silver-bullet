from datetime import datetime
from decimal import Decimal
from enum import Enum, StrEnum
from uuid import UUID, uuid4

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    String,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy import (
    Enum as SqlEnum,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.infrastructure.database import Base
from app.social.models import SocialPlatform, social_platform_enum


class ContentKind(StrEnum):
    SHORT_VIDEO = "short_video"


class ContentMediaKind(StrEnum):
    VIDEO = "video"
    IMAGE = "image"
    AUDIO = "audio"


class ContentMediaAcquisitionState(StrEnum):
    REFERENCED = "referenced"
    STORED = "stored"


def _enum_values(enum_type: type[Enum]) -> list[str]:
    return [str(member.value) for member in enum_type]


content_kind_enum = SqlEnum(
    ContentKind,
    values_callable=_enum_values,
    length=32,
    native_enum=False,
    create_constraint=False,
)
content_media_kind_enum = SqlEnum(
    ContentMediaKind,
    values_callable=_enum_values,
    length=32,
    native_enum=False,
    create_constraint=False,
)
content_media_acquisition_state_enum = SqlEnum(
    ContentMediaAcquisitionState,
    values_callable=_enum_values,
    length=32,
    native_enum=False,
    create_constraint=False,
)


class ContentItem(Base):
    """Canonical published content, not a platform-specific video type."""

    __tablename__ = "content_items"
    __table_args__ = (
        CheckConstraint("platform IN ('instagram')", name="content_item_platform"),
        CheckConstraint("kind IN ('short_video')", name="content_item_kind"),
        Index(
            "workspace_recent_account_content",
            "social_account_id",
            text("published_at DESC NULLS LAST"),
            text("id DESC"),
        ),
        UniqueConstraint(
            "social_account_id", "external_content_id", name="content_item_provider_identity"
        ),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    social_account_id: Mapped[UUID] = mapped_column(
        ForeignKey("social_accounts.id", ondelete="CASCADE")
    )
    platform: Mapped[SocialPlatform] = mapped_column(social_platform_enum)
    external_content_id: Mapped[str] = mapped_column(String(255))
    kind: Mapped[ContentKind] = mapped_column(content_kind_enum)
    caption: Mapped[str | None] = mapped_column(String)
    permalink: Mapped[str | None] = mapped_column(String(2048))
    published_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    duration_seconds: Mapped[Decimal | None] = mapped_column(Numeric(10, 3))
    raw_payload: Mapped[dict[str, object]] = mapped_column(JSONB, nullable=False)
    provider_api_version: Mapped[str | None] = mapped_column(String(64))
    fetched_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )


class ContentFeatureBaseline(Base):
    """Immutable deterministic canonical-content feature snapshot."""

    __tablename__ = "content_feature_baselines"
    __table_args__ = (
        UniqueConstraint("content_item_id", "version", name="content_feature_baseline_version"),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    content_item_id: Mapped[UUID] = mapped_column(
        ForeignKey("content_items.id", ondelete="CASCADE")
    )
    version: Mapped[int] = mapped_column(Integer)
    schema_version: Mapped[str] = mapped_column(String(32))
    features: Mapped[dict[str, object]] = mapped_column(JSONB)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


class ContentMediaAsset(Base):
    """Canonical provider-neutral source reference or durable media object."""

    __tablename__ = "content_media_assets"
    __table_args__ = (
        CheckConstraint(
            "media_kind IN ('video', 'image', 'audio')", name="content_media_asset_kind"
        ),
        UniqueConstraint("content_item_id", "sha256", name="content_media_asset_item_sha256"),
        UniqueConstraint(
            "content_item_id",
            "media_kind",
            "source_url",
            name="content_media_asset_source_reference",
        ),
        CheckConstraint(
            "acquisition_state IN ('referenced', 'stored')",
            name="content_media_asset_acquisition_state",
        ),
        CheckConstraint(
            "(acquisition_state = 'referenced' AND source_url IS NOT NULL) OR "
            "(acquisition_state = 'stored' AND storage_key IS NOT NULL "
            "AND content_type IS NOT NULL AND byte_size IS NOT NULL AND sha256 IS NOT NULL)",
            name="content_media_asset_storage_identity",
        ),
        Index("content_media_asset_item_created", "content_item_id", "created_at", "id"),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    content_item_id: Mapped[UUID] = mapped_column(
        ForeignKey("content_items.id", ondelete="CASCADE")
    )
    source_url: Mapped[str | None] = mapped_column(String(2048))
    preview_source: Mapped[str | None] = mapped_column(String(32))
    source_revision: Mapped[int] = mapped_column(Integer, default=1, nullable=False)
    acquisition_state: Mapped[ContentMediaAcquisitionState] = mapped_column(
        content_media_acquisition_state_enum
    )
    storage_key: Mapped[str | None] = mapped_column(String(1024))
    media_kind: Mapped[ContentMediaKind] = mapped_column(content_media_kind_enum)
    content_type: Mapped[str | None] = mapped_column(String(255))
    byte_size: Mapped[int | None] = mapped_column(Integer)
    sha256: Mapped[str | None] = mapped_column(String(64))
    width: Mapped[int | None] = mapped_column(Integer)
    height: Mapped[int | None] = mapped_column(Integer)
    duration_seconds: Mapped[Decimal | None] = mapped_column(Numeric(10, 3))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )


class ContentTranscript(Base):
    __tablename__ = "content_transcripts"
    __table_args__ = (
        CheckConstraint("origin IN ('manual', 'stt')", name="content_transcript_origin"),
        CheckConstraint(
            "(origin = 'manual' AND language IS NOT NULL AND stt_version IS NULL "
            "AND model_id IS NULL AND config_version IS NULL) OR "
            "(origin = 'stt' AND stt_version > 0 AND model_id IS NOT NULL "
            "AND config_version IS NOT NULL AND (text = '' OR language IS NOT NULL))",
            name="content_transcript_provenance",
        ),
        Index(
            "content_transcript_manual_identity",
            "media_asset_id",
            "language",
            "sha256",
            unique=True,
            postgresql_where=text("origin = 'manual'"),
        ),
        Index(
            "content_transcript_stt_identity",
            "media_asset_id",
            "stt_version",
            "model_id",
            "config_version",
            unique=True,
            postgresql_where=text("origin = 'stt'"),
        ),
        Index("content_transcript_asset_created", "media_asset_id", "created_at", "id"),
        Index(
            "representation_transcript_manual",
            "media_asset_id",
            "language",
            text("created_at DESC"),
            text("id DESC"),
            postgresql_where=text("origin = 'manual'"),
        ),
        Index(
            "representation_transcript_text_stt",
            "media_asset_id",
            "language",
            text("stt_version DESC"),
            text("model_id DESC"),
            text("config_version DESC"),
            text("id DESC"),
            postgresql_where=text("origin = 'stt' AND text <> ''"),
        ),
        Index(
            "representation_transcript_empty_stt",
            "media_asset_id",
            text("stt_version DESC"),
            text("model_id DESC"),
            text("config_version DESC"),
            text("id DESC"),
            postgresql_where=text("origin = 'stt' AND text = ''"),
        ),
    )
    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    media_asset_id: Mapped[UUID] = mapped_column(
        ForeignKey("content_media_assets.id", ondelete="CASCADE")
    )
    origin: Mapped[str] = mapped_column(String(16), default="manual", server_default="manual")
    language: Mapped[str | None] = mapped_column(String(32))
    text: Mapped[str] = mapped_column(String)
    sha256: Mapped[str] = mapped_column(String(64))
    stt_version: Mapped[int | None] = mapped_column(Integer)
    model_id: Mapped[str | None] = mapped_column(String(255))
    config_version: Mapped[str | None] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


class ContentTranscriptSegment(Base):
    __tablename__ = "content_transcript_segments"
    __table_args__ = (
        CheckConstraint("ordinal >= 0", name="content_transcript_segment_ordinal"),
        CheckConstraint("start_seconds >= 0", name="content_transcript_segment_start"),
        CheckConstraint("end_seconds >= start_seconds", name="content_transcript_segment_end"),
        UniqueConstraint("transcript_id", "ordinal", name="content_transcript_segment_order"),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    transcript_id: Mapped[UUID] = mapped_column(
        ForeignKey("content_transcripts.id", ondelete="CASCADE")
    )
    ordinal: Mapped[int] = mapped_column(Integer)
    start_seconds: Mapped[Decimal] = mapped_column(Numeric(10, 3))
    end_seconds: Mapped[Decimal] = mapped_column(Numeric(10, 3))
    text: Mapped[str] = mapped_column(String)


class ContentVideoAnalysis(Base):
    """Immutable Stage 5 technical and cut facts for exact stored bytes."""

    __tablename__ = "content_video_analyses"
    __table_args__ = (
        UniqueConstraint(
            "media_asset_id",
            "source_sha256",
            "schema_version",
            "measurement_version",
            "config_version",
            name="content_video_analysis_identity",
        ),
        CheckConstraint(
            "schema_version > 0 AND measurement_version > 0", name="content_video_analysis_versions"
        ),
        CheckConstraint("status IN ('observed', 'no_video')", name="content_video_analysis_status"),
        CheckConstraint("cut_count >= 0", name="content_video_analysis_cut_count"),
        CheckConstraint(
            "(status = 'observed' AND has_video_stream) OR "
            "(status = 'no_video' AND NOT has_video_stream AND width IS NULL "
            "AND height IS NULL AND frame_rate IS NULL AND cut_count = 0 "
            "AND cuts_per_minute IS NULL)",
            name="content_video_analysis_shape",
        ),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    media_asset_id: Mapped[UUID] = mapped_column(
        ForeignKey("content_media_assets.id", ondelete="CASCADE")
    )
    source_sha256: Mapped[str] = mapped_column(String(64))
    schema_version: Mapped[int] = mapped_column(Integer)
    measurement_version: Mapped[int] = mapped_column(Integer)
    config_version: Mapped[str] = mapped_column(String(64))
    status: Mapped[str] = mapped_column(String(16))
    duration_seconds: Mapped[Decimal | None] = mapped_column(Numeric())
    width: Mapped[int | None] = mapped_column(Integer)
    height: Mapped[int | None] = mapped_column(Integer)
    frame_rate: Mapped[str | None] = mapped_column(String(64))
    has_video_stream: Mapped[bool] = mapped_column(Boolean)
    has_audio_stream: Mapped[bool] = mapped_column(Boolean)
    cut_count: Mapped[int] = mapped_column(Integer)
    cuts_per_minute: Mapped[Decimal | None] = mapped_column(Numeric())
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


class ContentVideoCut(Base):
    """Ordered showinfo timestamps for a versioned video analysis."""

    __tablename__ = "content_video_cuts"
    __table_args__ = (
        CheckConstraint("ordinal >= 0", name="content_video_cut_ordinal"),
        CheckConstraint("timestamp_seconds >= 0", name="content_video_cut_timestamp"),
        UniqueConstraint("video_analysis_id", "ordinal", name="content_video_cut_order"),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    video_analysis_id: Mapped[UUID] = mapped_column(
        ForeignKey("content_video_analyses.id", ondelete="CASCADE")
    )
    ordinal: Mapped[int] = mapped_column(Integer)
    timestamp_seconds: Mapped[Decimal] = mapped_column(Numeric())


class ContentAudioAnalysis(Base):
    """Immutable Stage 7 decoded audio facts for exact stored bytes."""

    __tablename__ = "content_audio_analyses"
    __table_args__ = (
        UniqueConstraint(
            "media_asset_id",
            "source_sha256",
            "schema_version",
            "measurement_version",
            "config_version",
            name="content_audio_analysis_identity",
        ),
        CheckConstraint(
            "schema_version > 0 AND measurement_version > 0", name="content_audio_analysis_versions"
        ),
        CheckConstraint("status IN ('observed', 'no_audio')", name="content_audio_analysis_status"),
        CheckConstraint(
            "(status = 'no_audio' AND audio_duration_seconds IS NULL AND rms_dbfs IS NULL "
            "AND peak_dbfs IS NULL AND silence_fraction IS NULL AND active_audio_fraction IS NULL) "
            "OR (status = 'observed' AND audio_duration_seconds IS NOT NULL "
            "AND silence_fraction IS NOT NULL AND active_audio_fraction IS NOT NULL)",
            name="content_audio_analysis_shape",
        ),
        CheckConstraint(
            "audio_duration_seconds IS NULL OR audio_duration_seconds > 0",
            name="content_audio_analysis_duration",
        ),
        CheckConstraint(
            "silence_fraction IS NULL OR (silence_fraction >= 0 AND silence_fraction <= 1)",
            name="content_audio_analysis_silence",
        ),
        CheckConstraint(
            "active_audio_fraction IS NULL OR "
            "(active_audio_fraction >= 0 AND active_audio_fraction <= 1)",
            name="content_audio_analysis_active",
        ),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    media_asset_id: Mapped[UUID] = mapped_column(
        ForeignKey("content_media_assets.id", ondelete="CASCADE")
    )
    source_sha256: Mapped[str] = mapped_column(String(64))
    schema_version: Mapped[int] = mapped_column(Integer)
    measurement_version: Mapped[int] = mapped_column(Integer)
    config_version: Mapped[str] = mapped_column(String(64))
    status: Mapped[str] = mapped_column(String(16))
    audio_duration_seconds: Mapped[Decimal | None] = mapped_column(Numeric())
    rms_dbfs: Mapped[Decimal | None] = mapped_column(Numeric())
    peak_dbfs: Mapped[Decimal | None] = mapped_column(Numeric())
    silence_fraction: Mapped[Decimal | None] = mapped_column(Numeric())
    active_audio_fraction: Mapped[Decimal | None] = mapped_column(Numeric())
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


class ContentVisualOcrAnalysis(Base):
    """Immutable Stage 8 OCR run over exact stored video bytes."""

    __tablename__ = "content_visual_ocr_analyses"
    __table_args__ = (
        UniqueConstraint(
            "media_asset_id",
            "source_sha256",
            "schema_version",
            "frame_sampling_version",
            "ocr_version",
            "ocr_runtime_id",
            "ocr_config_version",
            "language",
            name="content_visual_ocr_analysis_identity",
        ),
        CheckConstraint(
            "schema_version > 0 AND frame_sampling_version > 0 AND ocr_version > 0",
            name="content_visual_ocr_analysis_versions",
        ),
        CheckConstraint(
            "status IN ('observed', 'no_video')", name="content_visual_ocr_analysis_status"
        ),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    media_asset_id: Mapped[UUID] = mapped_column(
        ForeignKey("content_media_assets.id", ondelete="CASCADE")
    )
    source_sha256: Mapped[str] = mapped_column(String(64))
    schema_version: Mapped[int] = mapped_column(Integer)
    frame_sampling_version: Mapped[int] = mapped_column(Integer)
    ocr_version: Mapped[int] = mapped_column(Integer)
    ocr_runtime_id: Mapped[str] = mapped_column(String(255))
    ocr_config_version: Mapped[str] = mapped_column(String(64))
    language: Mapped[str] = mapped_column(String(32))
    status: Mapped[str] = mapped_column(String(16))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


class ContentVisualOcrFrame(Base):
    __tablename__ = "content_visual_ocr_frames"
    __table_args__ = (
        CheckConstraint("ordinal >= 0", name="content_visual_ocr_frame_ordinal"),
        CheckConstraint(
            "requested_timestamp_seconds >= 0", name="content_visual_ocr_frame_timestamp"
        ),
        CheckConstraint("char_length(recognized_text) <= 2000", name="ocr_frame_text_chars"),
        CheckConstraint("octet_length(recognized_text) <= 4000", name="ocr_frame_text_bytes"),
        UniqueConstraint("ocr_analysis_id", "ordinal", name="content_visual_ocr_frame_order"),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    ocr_analysis_id: Mapped[UUID] = mapped_column(
        ForeignKey("content_visual_ocr_analyses.id", ondelete="CASCADE")
    )
    ordinal: Mapped[int] = mapped_column(Integer)
    requested_timestamp_seconds: Mapped[Decimal] = mapped_column(Numeric())
    recognized_text: Mapped[str] = mapped_column(String)


class ContentRepresentation(Base):
    """Immutable Level-2 assembly of exact durable Level-1 inputs."""

    __tablename__ = "content_representations"
    __table_args__ = (
        UniqueConstraint(
            "media_asset_id",
            "source_sha256",
            "representation_version",
            "input_sha256",
            name="content_representation_identity",
        ),
        CheckConstraint(
            "schema_version = 1 AND representation_version = 1",
            name="content_representation_versions",
        ),
        CheckConstraint("duration_seconds > 0", name="content_representation_duration"),
        Index(
            "decision_refresh_representation_current",
            "media_asset_id",
            "source_sha256",
            text("available_at DESC"),
            "id",
        ),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    media_asset_id: Mapped[UUID] = mapped_column(
        ForeignKey("content_media_assets.id", ondelete="CASCADE")
    )
    source_sha256: Mapped[str] = mapped_column(String(64))
    schema_version: Mapped[int] = mapped_column(Integer)
    representation_version: Mapped[int] = mapped_column(Integer)
    input_sha256: Mapped[str] = mapped_column(String(64))
    video_analysis_id: Mapped[UUID] = mapped_column(ForeignKey("content_video_analyses.id"))
    transcript_id: Mapped[UUID | None] = mapped_column(ForeignKey("content_transcripts.id"))
    audio_analysis_id: Mapped[UUID | None] = mapped_column(ForeignKey("content_audio_analyses.id"))
    ocr_analysis_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("content_visual_ocr_analyses.id")
    )
    duration_seconds: Mapped[Decimal] = mapped_column(Numeric())
    evidence: Mapped[dict[str, object]] = mapped_column(JSONB)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    # NULL on rows predating Stage 11.5; DB write clock for new rows.
    available_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), server_default=func.clock_timestamp()
    )


class ContentDataset(Base):
    """Frozen exact-ID snapshot of content representations."""

    __tablename__ = "content_datasets"
    __table_args__ = (
        UniqueConstraint("fingerprint", name="content_dataset_fingerprint"),
        CheckConstraint(
            "schema_version = 1 AND definition_version > 0 AND representation_version = 1 "
            "AND row_schema_version = 1 AND split_policy_version > 0",
            name="content_dataset_versions",
        ),
        CheckConstraint("member_count > 0", name="content_dataset_nonempty"),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True)
    fingerprint: Mapped[str] = mapped_column(String(64), nullable=False)
    schema_version: Mapped[int] = mapped_column(Integer, nullable=False)
    definition_version: Mapped[int] = mapped_column(Integer, nullable=False)
    representation_version: Mapped[int] = mapped_column(Integer, nullable=False)
    row_schema_version: Mapped[int] = mapped_column(Integer, nullable=False)
    split_policy_version: Mapped[int] = mapped_column(Integer, nullable=False)
    definition: Mapped[dict[str, object]] = mapped_column(JSONB, nullable=False)
    member_count: Mapped[int] = mapped_column(Integer, nullable=False)
    is_frozen: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=text("false"))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


class ContentSemanticAnnotation(Base):
    """Immutable semantic interpretation of one exact representation."""

    __tablename__ = "content_semantic_annotations"
    __table_args__ = (
        UniqueConstraint("identity_sha256", name="content_semantic_annotation_identity"),
        CheckConstraint("annotation_schema_version > 0", name="semantic_annotation_schema"),
        CheckConstraint(
            "status IN ('completed', 'insufficient_evidence')", name="semantic_annotation_status"
        ),
        CheckConstraint(
            "octet_length(payload::text) <= 4096", name="semantic_annotation_payload_size"
        ),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    representation_id: Mapped[UUID] = mapped_column(
        ForeignKey("content_representations.id"), nullable=False, index=True
    )
    representation_fingerprint: Mapped[str] = mapped_column(String(64), nullable=False)
    annotation_schema_version: Mapped[int] = mapped_column(Integer, nullable=False)
    provider: Mapped[str] = mapped_column(String(80), nullable=False)
    model: Mapped[str] = mapped_column(String(160), nullable=False)
    runtime_version: Mapped[str] = mapped_column(String(160), nullable=False)
    prompt_template_version: Mapped[int] = mapped_column(Integer, nullable=False)
    config_version: Mapped[str] = mapped_column(String(80), nullable=False)
    input_fingerprint: Mapped[str] = mapped_column(String(64), nullable=False)
    identity_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    output_fingerprint: Mapped[str] = mapped_column(String(64), nullable=False)
    status: Mapped[str] = mapped_column(String(32), nullable=False)
    payload: Mapped[dict[str, object]] = mapped_column(JSONB, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    # Kept distinct from created_at, which records transaction start.
    available_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), server_default=func.clock_timestamp()
    )


class SemanticHumanLabel(Base):
    """Immutable narrow reviewer label for one exact representation."""

    __tablename__ = "semantic_human_labels"
    __table_args__ = (
        UniqueConstraint("fingerprint", name="semantic_human_label_fingerprint"),
        CheckConstraint("schema_version = 1", name="semantic_human_label_schema"),
        CheckConstraint(
            "field IN ('hook.present', 'call_to_action.present', 'primary_topic_agreement')",
            name="semantic_human_label_field",
        ),
        CheckConstraint(
            "(field IN ('hook.present', 'call_to_action.present') AND label IN ('true', 'false')) "
            "OR (field = 'primary_topic_agreement' AND label IN "
            "('agree', 'related', 'disagree', 'uncertain'))",
            name="semantic_human_label_value",
        ),
        CheckConstraint(
            "(field = 'primary_topic_agreement' AND annotation_id IS NOT NULL) OR "
            "(field <> 'primary_topic_agreement' AND annotation_id IS NULL)",
            name="semantic_human_label_annotation_scope",
        ),
        CheckConstraint("length(notes) <= 500", name="semantic_human_label_notes"),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True)
    fingerprint: Mapped[str] = mapped_column(String(64), nullable=False)
    representation_id: Mapped[UUID] = mapped_column(
        ForeignKey("content_representations.id"), nullable=False
    )
    annotation_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("content_semantic_annotations.id")
    )
    field: Mapped[str] = mapped_column(String(40), nullable=False)
    label: Mapped[str] = mapped_column(String(16), nullable=False)
    reviewer_id: Mapped[str] = mapped_column(String(80), nullable=False)
    schema_version: Mapped[int] = mapped_column(Integer, nullable=False)
    notes: Mapped[str | None] = mapped_column(String(500))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class ContentDatasetMember(Base):
    __tablename__ = "content_dataset_members"
    __table_args__ = (
        UniqueConstraint("dataset_id", "representation_id", name="content_dataset_member_identity"),
        UniqueConstraint("dataset_id", "ordinal", name="content_dataset_member_order"),
        CheckConstraint("ordinal >= 0", name="content_dataset_member_ordinal"),
        CheckConstraint(
            "split IN ('train', 'validation', 'test')", name="content_dataset_member_split"
        ),
    )

    dataset_id: Mapped[UUID] = mapped_column(ForeignKey("content_datasets.id"), primary_key=True)
    representation_id: Mapped[UUID] = mapped_column(
        ForeignKey("content_representations.id"), primary_key=True
    )
    ordinal: Mapped[int] = mapped_column(Integer, nullable=False)
    split: Mapped[str] = mapped_column(String(16), nullable=False)
    row_sha256: Mapped[str] = mapped_column(String(64), nullable=False)


class ContentVisualObservation(Base):
    """Immutable creator-authored visual fact for one canonical media asset."""

    __tablename__ = "content_visual_observations"
    __table_args__ = (
        UniqueConstraint(
            "media_asset_id",
            "observed_at_ms",
            "observation_kind",
            "sha256",
            name="content_visual_observation_idempotency",
        ),
        Index(
            "content_visual_observation_asset_timeline",
            "media_asset_id",
            "observed_at_ms",
            "id",
        ),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    media_asset_id: Mapped[UUID] = mapped_column(
        ForeignKey("content_media_assets.id", ondelete="CASCADE")
    )
    observed_at_ms: Mapped[int] = mapped_column(Integer)
    observation_kind: Mapped[str] = mapped_column(String(64))
    observation: Mapped[str] = mapped_column(String(1000))
    sha256: Mapped[str] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


class MetricSnapshot(Base):
    """An append-only observed metric value rather than a mutable latest aggregate."""

    __tablename__ = "metric_snapshots"
    __table_args__ = (
        Index(
            "decision_refresh_metric_window", "content_item_id", "metric_name", "observed_at", "id"
        ),
        UniqueConstraint(
            "content_item_id",
            "metric_name",
            "observed_at",
            name="metric_snapshot_observation",
        ),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    content_item_id: Mapped[UUID] = mapped_column(
        ForeignKey("content_items.id", ondelete="CASCADE")
    )
    provider_payload_id: Mapped[UUID] = mapped_column(ForeignKey("provider_payloads.id"))
    metric_name: Mapped[str] = mapped_column(String(128))
    metric_value: Mapped[Decimal] = mapped_column(Numeric(20, 6))
    observed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    fetched_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    # NULL means that first system availability is unknown (pre-0034 rows).
    metric_available_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), server_default=func.clock_timestamp()
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


class AsOfPerformanceBaseline(Base):
    """Frozen publication-time median with exact available historical sources."""

    __tablename__ = "as_of_performance_baselines"
    __table_args__ = (
        UniqueConstraint("fingerprint", name="as_of_performance_baseline_fingerprint"),
        CheckConstraint(
            "decision_time_policy_version = 1 AND availability_policy_version = 1 "
            "AND baseline_policy_version = 1 AND horizon_policy_version = 1",
            name="as_of_performance_baseline_versions",
        ),
        CheckConstraint("member_count >= 0", name="as_of_performance_baseline_count"),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True)
    fingerprint: Mapped[str] = mapped_column(String(64), nullable=False)
    creator_id: Mapped[UUID] = mapped_column(ForeignKey("creators.id"), nullable=False)
    social_account_id: Mapped[UUID] = mapped_column(
        ForeignKey("social_accounts.id"), nullable=False
    )
    target_content_item_id: Mapped[UUID] = mapped_column(
        ForeignKey("content_items.id"), nullable=False
    )
    decision_time: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    metric_name: Mapped[str] = mapped_column(String(64), nullable=False)
    horizon: Mapped[str] = mapped_column(String(16), nullable=False)
    median_value: Mapped[Decimal | None] = mapped_column(Numeric(30, 12))
    unavailable_reason: Mapped[str | None] = mapped_column(String(80))
    member_count: Mapped[int] = mapped_column(Integer, nullable=False)
    decision_time_policy_version: Mapped[int] = mapped_column(Integer, nullable=False)
    availability_policy_version: Mapped[int] = mapped_column(Integer, nullable=False)
    baseline_policy_version: Mapped[int] = mapped_column(Integer, nullable=False)
    horizon_policy_version: Mapped[int] = mapped_column(Integer, nullable=False)
    is_frozen: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class AsOfPerformanceBaselineMember(Base):
    __tablename__ = "as_of_performance_baseline_members"
    __table_args__ = (
        UniqueConstraint("baseline_id", "content_item_id", name="as_of_baseline_member_content"),
    )

    baseline_id: Mapped[UUID] = mapped_column(
        ForeignKey("as_of_performance_baselines.id"), primary_key=True
    )
    ordinal: Mapped[int] = mapped_column(Integer, primary_key=True)
    content_item_id: Mapped[UUID] = mapped_column(ForeignKey("content_items.id"), nullable=False)
    snapshot_id: Mapped[UUID] = mapped_column(ForeignKey("metric_snapshots.id"), nullable=False)
    published_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    observed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    available_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    metric_value: Mapped[Decimal] = mapped_column(Numeric(30, 12), nullable=False)


class PerformanceExampleManifest(Base):
    """Frozen creator/account scoped evaluation state at one exact cutoff."""

    __tablename__ = "performance_example_manifests"
    __table_args__ = (
        UniqueConstraint("fingerprint", name="performance_example_manifest_fingerprint"),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True)
    fingerprint: Mapped[str] = mapped_column(String(64), nullable=False)
    creator_id: Mapped[UUID] = mapped_column(ForeignKey("creators.id"), nullable=False)
    social_account_id: Mapped[UUID] = mapped_column(
        ForeignKey("social_accounts.id"), nullable=False
    )
    metric_name: Mapped[str] = mapped_column(String(64), nullable=False)
    horizon: Mapped[str] = mapped_column(String(16), nullable=False)
    semantic_producer: Mapped[dict[str, object] | None] = mapped_column(JSONB)
    evaluation_cutoff: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    decision_time_policy_version: Mapped[int] = mapped_column(Integer, nullable=False)
    availability_policy_version: Mapped[int] = mapped_column(Integer, nullable=False)
    feature_availability_policy_version: Mapped[int] = mapped_column(Integer, nullable=False)
    label_policy_version: Mapped[int] = mapped_column(Integer, nullable=False)
    split_policy_version: Mapped[int] = mapped_column(Integer, nullable=False)
    example_count: Mapped[int] = mapped_column(Integer, nullable=False)
    is_frozen: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class PerformanceExample(Base):
    __tablename__ = "performance_examples"
    __table_args__ = (
        UniqueConstraint("manifest_id", "content_item_id", name="performance_example_content"),
    )

    manifest_id: Mapped[UUID] = mapped_column(
        ForeignKey("performance_example_manifests.id"), primary_key=True
    )
    ordinal: Mapped[int] = mapped_column(Integer, primary_key=True)
    content_item_id: Mapped[UUID] = mapped_column(ForeignKey("content_items.id"), nullable=False)
    representation_id: Mapped[UUID | None] = mapped_column(ForeignKey("content_representations.id"))
    annotation_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("content_semantic_annotations.id")
    )
    decision_time: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    feature_available_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    baseline_id: Mapped[UUID | None] = mapped_column(ForeignKey("as_of_performance_baselines.id"))
    baseline_available: Mapped[bool] = mapped_column(Boolean, nullable=False)
    label_snapshot_id: Mapped[UUID | None] = mapped_column(ForeignKey("metric_snapshots.id"))
    label_observed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    label_available_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    label_value: Mapped[Decimal | None] = mapped_column(Numeric(30, 12))
    absolute_error: Mapped[Decimal | None] = mapped_column(Numeric(30, 12))
    signed_error: Mapped[Decimal | None] = mapped_column(Numeric(30, 12))
    missing_reason: Mapped[str | None] = mapped_column(String(80))
    split: Mapped[str | None] = mapped_column(String(16))
    media_sha256: Mapped[str | None] = mapped_column(String(64))


class MetricHorizonCollectionAttempt(Base):
    """One consumed provider-fetch opportunity for a content publication-age horizon."""

    __tablename__ = "metric_horizon_collection_attempts"
    __table_args__ = (
        UniqueConstraint(
            "content_item_id", "horizon", name="metric_horizon_collection_attempt_identity"
        ),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    content_item_id: Mapped[UUID] = mapped_column(
        ForeignKey("content_items.id", ondelete="CASCADE")
    )
    horizon: Mapped[str] = mapped_column(String(16))
    attempted_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class ComparablePerformanceEvidence(Base):
    """Frozen one-metric distribution against exact earlier same-account observations."""

    __tablename__ = "comparable_performance_evidence"
    __table_args__ = (
        UniqueConstraint("fingerprint", name="comparable_performance_evidence_fingerprint"),
        CheckConstraint(
            "schema_version = 1 AND horizon_policy_version = 1 AND "
            "comparison_policy_version = 1 AND metric_formula_version = 1",
            name="comparable_performance_versions",
        ),
        CheckConstraint("member_count >= 5", name="comparable_performance_minimum"),
        CheckConstraint(
            "target_value >= 0 AND median_value >= 0", name="comparable_performance_values"
        ),
        CheckConstraint(
            "percentile_rank >= 0 AND percentile_rank <= 1",
            name="comparable_performance_percentile",
        ),
        CheckConstraint("target_age_seconds >= 0", name="comparable_performance_target_age"),
        Index(
            "ix_comparable_performance_target", "target_content_item_id", "horizon", "metric_name"
        ),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True)
    fingerprint: Mapped[str] = mapped_column(String(64), nullable=False)
    population_fingerprint: Mapped[str] = mapped_column(String(64), nullable=False)
    target_content_item_id: Mapped[UUID] = mapped_column(
        ForeignKey("content_items.id"), nullable=False
    )
    creator_id: Mapped[UUID] = mapped_column(ForeignKey("creators.id"), nullable=False)
    social_account_id: Mapped[UUID] = mapped_column(
        ForeignKey("social_accounts.id"), nullable=False
    )
    provider: Mapped[str] = mapped_column(String(32), nullable=False)
    content_kind: Mapped[str] = mapped_column(String(32), nullable=False)
    representation_id: Mapped[UUID | None] = mapped_column(ForeignKey("content_representations.id"))
    metric_name: Mapped[str] = mapped_column(String(64), nullable=False)
    metric_unit: Mapped[str] = mapped_column(String(16), nullable=False)
    horizon: Mapped[str] = mapped_column(String(16), nullable=False)
    schema_version: Mapped[int] = mapped_column(Integer, nullable=False)
    horizon_policy_version: Mapped[int] = mapped_column(Integer, nullable=False)
    comparison_policy_version: Mapped[int] = mapped_column(Integer, nullable=False)
    metric_formula_version: Mapped[int] = mapped_column(Integer, nullable=False)
    target_published_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    target_observed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    target_age_seconds: Mapped[Decimal] = mapped_column(Numeric(20, 6), nullable=False)
    target_snapshot_id: Mapped[UUID] = mapped_column(
        ForeignKey("metric_snapshots.id"), nullable=False
    )
    target_denominator_snapshot_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("metric_snapshots.id")
    )
    target_value: Mapped[Decimal] = mapped_column(Numeric(30, 12), nullable=False)
    member_count: Mapped[int] = mapped_column(Integer, nullable=False)
    median_value: Mapped[Decimal] = mapped_column(Numeric(30, 12), nullable=False)
    percentile_rank: Mapped[Decimal] = mapped_column(Numeric(20, 12), nullable=False)
    difference_from_median: Mapped[Decimal] = mapped_column(Numeric(30, 12), nullable=False)
    ratio_to_median: Mapped[Decimal | None] = mapped_column(Numeric(30, 12))
    is_frozen: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    # Database freeze-time wall clock; NULL on pre-0035 artifacts.
    available_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class ComparablePerformanceEvidenceMember(Base):
    """One exact historical observation in a frozen evidence population."""

    __tablename__ = "comparable_performance_evidence_members"
    __table_args__ = (
        UniqueConstraint(
            "evidence_id", "content_item_id", name="comparable_performance_member_content"
        ),
        CheckConstraint("ordinal >= 0", name="comparable_performance_member_ordinal"),
        CheckConstraint(
            "metric_value >= 0 AND age_seconds >= 0", name="comparable_performance_member_values"
        ),
    )

    evidence_id: Mapped[UUID] = mapped_column(
        ForeignKey("comparable_performance_evidence.id"), primary_key=True
    )
    ordinal: Mapped[int] = mapped_column(Integer, primary_key=True)
    content_item_id: Mapped[UUID] = mapped_column(ForeignKey("content_items.id"), nullable=False)
    published_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    observed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    age_seconds: Mapped[Decimal] = mapped_column(Numeric(20, 6), nullable=False)
    snapshot_id: Mapped[UUID] = mapped_column(ForeignKey("metric_snapshots.id"), nullable=False)
    denominator_snapshot_id: Mapped[UUID | None] = mapped_column(ForeignKey("metric_snapshots.id"))
    metric_value: Mapped[Decimal] = mapped_column(Numeric(30, 12), nullable=False)


class ContentPerformanceAssociation(Base):
    """Frozen descriptive association over one exact same-account cohort."""

    __tablename__ = "content_performance_associations"
    __table_args__ = (
        UniqueConstraint("fingerprint", name="content_performance_association_fingerprint"),
        CheckConstraint(
            "schema_version = 1 AND association_policy_version = 1",
            name="content_performance_association_versions",
        ),
        CheckConstraint(
            "candidate_count >= eligible_count AND eligible_count >= 10",
            name="content_performance_association_counts",
        ),
        CheckConstraint(
            "member_count = eligible_count", name="content_performance_association_members"
        ),
        CheckConstraint(
            "excluded_missing_feature >= 0 AND excluded_missing_performance >= 0 "
            "AND candidate_count = eligible_count + excluded_missing_feature + "
            "excluded_missing_performance",
            name="content_performance_association_accounting",
        ),
        CheckConstraint(
            "sparse_group_count >= 0 AND sparse_group_count <= eligible_count",
            name="content_performance_association_sparse",
        ),
        Index(
            "ix_content_performance_association_scope",
            "social_account_id",
            "feature",
            "metric_name",
            "horizon",
            "analysis_cutoff_published_at",
        ),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True)
    fingerprint: Mapped[str] = mapped_column(String(64), nullable=False)
    cohort_fingerprint: Mapped[str] = mapped_column(String(64), nullable=False)
    creator_id: Mapped[UUID] = mapped_column(ForeignKey("creators.id"), nullable=False)
    social_account_id: Mapped[UUID] = mapped_column(
        ForeignKey("social_accounts.id"), nullable=False
    )
    provider: Mapped[str] = mapped_column(String(32), nullable=False)
    content_kind: Mapped[str] = mapped_column(String(32), nullable=False)
    feature: Mapped[str] = mapped_column(String(32), nullable=False)
    metric_name: Mapped[str] = mapped_column(String(64), nullable=False)
    metric_unit: Mapped[str] = mapped_column(String(16), nullable=False)
    horizon: Mapped[str] = mapped_column(String(16), nullable=False)
    performance_signal: Mapped[str] = mapped_column(String(40), nullable=False)
    analysis_cutoff_published_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False
    )
    schema_version: Mapped[int] = mapped_column(Integer, nullable=False)
    association_policy_version: Mapped[int] = mapped_column(Integer, nullable=False)
    definition: Mapped[dict[str, object]] = mapped_column(JSONB, nullable=False)
    summary: Mapped[dict[str, object]] = mapped_column(JSONB, nullable=False)
    candidate_count: Mapped[int] = mapped_column(Integer, nullable=False)
    eligible_count: Mapped[int] = mapped_column(Integer, nullable=False)
    excluded_missing_feature: Mapped[int] = mapped_column(Integer, nullable=False)
    excluded_missing_performance: Mapped[int] = mapped_column(Integer, nullable=False)
    sparse_group_count: Mapped[int] = mapped_column(Integer, nullable=False)
    member_count: Mapped[int] = mapped_column(Integer, nullable=False)
    is_frozen: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    # Database freeze-time wall clock; NULL on pre-0035 artifacts.
    available_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class ContentPerformanceAssociationMember(Base):
    """One exact representation, annotation, and Stage 10 target evidence join."""

    __tablename__ = "content_performance_association_members"
    __table_args__ = (
        UniqueConstraint(
            "association_id",
            "content_item_id",
            name="content_performance_association_member_content",
        ),
        CheckConstraint("ordinal >= 0", name="content_performance_association_member_ordinal"),
        CheckConstraint(
            "performance_value >= 0", name="content_performance_association_member_value"
        ),
    )

    association_id: Mapped[UUID] = mapped_column(
        ForeignKey("content_performance_associations.id"), primary_key=True
    )
    ordinal: Mapped[int] = mapped_column(Integer, primary_key=True)
    representation_id: Mapped[UUID] = mapped_column(
        ForeignKey("content_representations.id"), nullable=False
    )
    annotation_id: Mapped[UUID] = mapped_column(
        ForeignKey("content_semantic_annotations.id"), nullable=False
    )
    performance_evidence_id: Mapped[UUID] = mapped_column(
        ForeignKey("comparable_performance_evidence.id"), nullable=False
    )
    content_item_id: Mapped[UUID] = mapped_column(ForeignKey("content_items.id"), nullable=False)
    published_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    feature_value: Mapped[str] = mapped_column(String(120), nullable=False)
    performance_value: Mapped[Decimal] = mapped_column(Numeric(30, 12), nullable=False)

"""Network, storage, and database boundary for acquisition workflow."""

from uuid import UUID

from temporalio import activity
from temporalio.exceptions import ApplicationError

from app.config import get_settings
from app.content.analysis_retry import AnalysisRecoveryContext
from app.content.media_acquisition import (
    AcquireContentMediaAsset,
    AcquireContentMediaAssetInput,
    ContentMediaAcquisitionNotFoundError,
    StaleMediaReferenceError,
)
from app.infrastructure.media_downloader import (
    HttpxMediaDownloader,
    MediaDownloadPermanentError,
    UnsafeMediaUrlError,
)
from app.infrastructure.object_storage import S3ObjectStorage
from app.infrastructure.persistence.content_media_asset_uow import (
    SqlAlchemyContentMediaAssetUnitOfWork,
)
from app.infrastructure.reel_preview import FfmpegReelPreview
from app.infrastructure.studio_resource import local_media_resource
from app.workflows.media_acquisition import ACQUIRE_MEDIA_ACTIVITY, MediaAcquisitionWorkflowInput


class MediaAcquisitionActivities:
    def __init__(self, service: AcquireContentMediaAsset | None = None) -> None:
        if service is None:
            settings = get_settings()
            service = AcquireContentMediaAsset(
                SqlAlchemyContentMediaAssetUnitOfWork(),
                HttpxMediaDownloader(max_download_bytes=settings.media_download_max_bytes),
                S3ObjectStorage(
                    endpoint_url=settings.s3_endpoint_url,
                    access_key=settings.s3_access_key,
                    secret_key=settings.s3_secret_key,
                    bucket=settings.s3_bucket,
                ),
                preview_generator=FfmpegReelPreview(),
            )
        self._service = service

    @activity.defn(name=ACQUIRE_MEDIA_ACTIVITY)
    @local_media_resource
    async def acquire_content_media_asset(self, data: MediaAcquisitionWorkflowInput) -> UUID:
        try:
            asset = await self._service.execute(
                AcquireContentMediaAssetInput(
                    None,
                    data.asset_id,
                    data.source_revision,
                    AnalysisRecoveryContext(
                        asset_id=data.asset_id,
                        generation=data.generation,
                        source_revision=data.source_revision,
                        source_sha256=data.source_sha256,
                    )
                    if data.generation
                    else None,
                )
            )
        except (
            ContentMediaAcquisitionNotFoundError,
            StaleMediaReferenceError,
            UnsafeMediaUrlError,
            MediaDownloadPermanentError,
        ) as error:
            raise ApplicationError(
                "Media reference cannot be acquired", type=type(error).__name__, non_retryable=True
            ) from None
        except Exception:
            raise ApplicationError(
                "Media acquisition is temporarily unavailable",
                type="MediaAcquisitionTransientError",
            ) from None
        return asset.id

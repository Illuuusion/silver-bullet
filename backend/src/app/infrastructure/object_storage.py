"""S3-compatible object storage adapter for canonical media bytes."""

import asyncio
from hashlib import sha256
from pathlib import Path
from typing import Any, cast

import boto3

from app.content.media_measurements import (
    MaterializedStoredObject,
    VideoMeasurementIntegrityError,
    VideoMeasurementTransientError,
)


class S3ObjectStorage:
    def __init__(
        self, *, endpoint_url: str, access_key: str, secret_key: str, bucket: str
    ) -> None:
        self._bucket = bucket
        self._client: Any = cast(
            Any,
            boto3.client(  # pyright: ignore[reportUnknownMemberType]
                "s3",
                endpoint_url=endpoint_url,
                aws_access_key_id=access_key,
                aws_secret_access_key=secret_key,
            ),
        )

    async def put_object(self, key: str, source: Path, content_type: str) -> None:
        await asyncio.to_thread(self._put_object, key, source, content_type)

    def _put_object(self, key: str, source: Path, content_type: str) -> None:
        with source.open("rb") as body:
            self._client.put_object(
                Bucket=self._bucket, Key=key, Body=body, ContentType=content_type
            )

    async def delete_object(self, key: str) -> None:
        await asyncio.to_thread(self._client.delete_object, Bucket=self._bucket, Key=key)

    async def download_to_file(
        self, storage_key: str, destination: Path, *, max_bytes: int
    ) -> MaterializedStoredObject:
        try:
            return await asyncio.to_thread(
                self._download_to_file, storage_key, destination, max_bytes
            )
        except (VideoMeasurementIntegrityError, VideoMeasurementTransientError):
            raise
        except Exception as error:
            raise VideoMeasurementTransientError(
                "stored object could not be materialized"
            ) from error

    def _download_to_file(
        self, storage_key: str, destination: Path, max_bytes: int
    ) -> MaterializedStoredObject:
        response = self._client.get_object(Bucket=self._bucket, Key=storage_key)
        body = response["Body"]
        digest = sha256()
        byte_size = 0
        try:
            with destination.open("wb") as target:
                while chunk := body.read(65_536):
                    byte_size += len(chunk)
                    if byte_size > max_bytes:
                        raise VideoMeasurementIntegrityError(
                            "stored object exceeds measurement limit"
                        )
                    digest.update(chunk)
                    target.write(chunk)
        finally:
            body.close()
        return MaterializedStoredObject(byte_size=byte_size, sha256=digest.hexdigest())

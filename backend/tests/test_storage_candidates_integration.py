"""Synthetic S3 contract and security checks; explicit disposable endpoints only."""

import asyncio
import base64
import json
import os
from hashlib import sha256
from pathlib import Path
from typing import Any, cast
from uuid import uuid4

import boto3
import httpx
import pytest
from botocore.config import Config
from botocore.exceptions import ClientError, EndpointConnectionError

from app.content.media_measurements import (
    VideoMeasurementIntegrityError,
    VideoMeasurementTransientError,
)
from app.infrastructure.object_storage import S3ObjectStorage

KEY = "synthetic-closure"
SECRET = "synthetic-closure-only-not-production"
StorageFixture = tuple[str, str, S3ObjectStorage, Any]


@pytest.fixture(params=["http://127.0.0.1:59100", "http://127.0.0.1:59101"])
def storage(request: pytest.FixtureRequest) -> StorageFixture:
    if os.environ.get("RUN_STORAGE_CANDIDATES") != "1":
        pytest.skip("explicit disposable storage rehearsal required")
    endpoint = cast(str, request.param)
    bucket = "closure-" + uuid4().hex
    adapter = S3ObjectStorage(
        endpoint_url=endpoint, access_key=KEY, secret_key=SECRET, bucket=bucket
    )
    client: Any = adapter._client  # pyright: ignore[reportPrivateUsage]
    client.create_bucket(Bucket=bucket)
    # All retained data is synthetic; preserve failed-test objects for inspection.
    return endpoint, bucket, adapter, client


@pytest.mark.asyncio
async def test_streaming_namespace_head_metadata_delete(
    storage: StorageFixture, tmp_path: Path
) -> None:
    endpoint, bucket, adapter, client = storage
    data = bytes(range(256)) * 32769
    source, target = tmp_path / "source", tmp_path / "target"
    source.write_bytes(data)
    key = f"media/{uuid4()}/{uuid4()}/1/{sha256(data).hexdigest()}.mp4"
    await adapter.put_object(key, source, "video/mp4")
    head = client.head_object(Bucket=bucket, Key=key)
    assert head["ContentLength"] == len(data)
    assert head["ContentType"] == "video/mp4"
    result = await adapter.download_to_file(key, target, max_bytes=len(data))
    assert result.byte_size == len(data) and result.sha256 == sha256(data).hexdigest()
    assert target.read_bytes() == data
    with pytest.raises(VideoMeasurementIntegrityError):
        await adapter.download_to_file(key, target, max_bytes=17)
    # A failed bounded read must release its HTTP connection.
    await adapter.download_to_file(key, target, max_bytes=len(data))
    client.put_object(
        Bucket=bucket,
        Key="metadata",
        Body=b"synthetic",
        ContentType="image/jpeg",
        Metadata={"source-sha256": sha256(b"synthetic").hexdigest()},
    )
    meta = client.head_object(Bucket=bucket, Key="metadata")
    assert meta["Metadata"] == {"source-sha256": sha256(b"synthetic").hexdigest()}
    # Namespace and Unicode survive API round trips; application keys use UUIDs.
    for name in [
        "account-a/thumbnails/1.jpg",
        "account-b/thumbnails/1.jpg",
        "synthetic/проба +%.bin",
    ]:
        client.put_object(Bucket=bucket, Key=name, Body=name.encode())
        response = client.get_object(Bucket=bucket, Key=name)
        with response["Body"] as body:
            assert body.read() == name.encode()
    assert httpx.get(f"{endpoint}/{bucket}/{key}").status_code in (401, 403)
    assert httpx.get(f"{endpoint}/{bucket}/account-a/thumbnails/1.jpg").status_code in (401, 403)
    await adapter.delete_object(key)
    await adapter.delete_object(key)
    with pytest.raises(ClientError) as error:
        client.head_object(Bucket=bucket, Key=key)
    error_response = cast(Any, error.value.response)  # pyright: ignore[reportUnknownMemberType]
    assert error_response["ResponseMetadata"]["HTTPStatusCode"] == 404
    with pytest.raises(VideoMeasurementTransientError):
        await adapter.download_to_file(key, target, max_bytes=len(data))


def test_checksums_multipart_and_abort(storage: StorageFixture) -> None:
    _, bucket, _, client = storage
    data = b"synthetic-checksum" * 65536
    checksum = base64.b64encode(sha256(data).digest()).decode()
    client.put_object(
        Bucket=bucket,
        Key="checksum",
        Body=data,
        ChecksumAlgorithm="SHA256",
        ChecksumSHA256=checksum,
    )
    with pytest.raises(ClientError):
        client.put_object(
            Bucket=bucket,
            Key="bad-checksum",
            Body=data,
            ChecksumAlgorithm="SHA256",
            ChecksumSHA256=base64.b64encode(b"x" * 32).decode(),
        )
    parts = [b"a" * (5 * 1024**2), b"b" * 1024]
    upload = client.create_multipart_upload(Bucket=bucket, Key="multipart", ContentType="video/mp4")
    uploaded: list[dict[str, Any]] = []
    for index, part in enumerate(parts, 1):
        result = client.upload_part(
            Bucket=bucket, Key="multipart", UploadId=upload["UploadId"], PartNumber=index, Body=part
        )
        uploaded.append({"ETag": result["ETag"], "PartNumber": index})
    client.complete_multipart_upload(
        Bucket=bucket,
        Key="multipart",
        UploadId=upload["UploadId"],
        MultipartUpload={"Parts": uploaded},
    )
    response = client.get_object(Bucket=bucket, Key="multipart")
    with response["Body"] as body:
        assert sha256(body.read()).digest() == sha256(b"".join(parts)).digest()
    aborted = client.create_multipart_upload(Bucket=bucket, Key="aborted")
    client.abort_multipart_upload(Bucket=bucket, Key="aborted", UploadId=aborted["UploadId"])
    assert not client.list_multipart_uploads(Bucket=bucket).get("Uploads")


def test_private_policies_wrong_credentials_and_bucket_isolation(storage: StorageFixture) -> None:
    endpoint, bucket, _, client = storage
    client.put_object(Bucket=bucket, Key="blocked", Body=b"synthetic")
    policy = {
        "Version": "2012-10-17",
        "Statement": [
            {
                "Effect": "Deny",
                "Principal": "*",
                "Action": ["s3:GetObject", "s3:PutObject", "s3:DeleteObject"],
                "Resource": f"arn:aws:s3:::{bucket}/blocked",
            }
        ],
    }
    client.put_bucket_policy(Bucket=bucket, Policy=json.dumps(policy))
    assert (
        json.loads(client.get_bucket_policy(Bucket=bucket)["Policy"])["Statement"]
        == policy["Statement"]
    )
    for operation in ["get_object", "delete_object", "put_object"]:
        kwargs: dict[str, Any] = {"Bucket": bucket, "Key": "blocked"}
        if operation == "put_object":
            kwargs["Body"] = b"denied"
        with pytest.raises(ClientError):
            getattr(client, operation)(**kwargs)
    client.delete_bucket_policy(Bucket=bucket)
    bad = cast(
        Any,
        boto3.client(  # pyright: ignore[reportUnknownMemberType]
            "s3",
            endpoint_url=endpoint,
            aws_access_key_id=KEY,
            aws_secret_access_key="wrong-synthetic-secret",
            region_name="us-east-1",
        ),
    )
    with pytest.raises(ClientError):
        bad.put_object(Bucket=bucket, Key="bad-signature", Body=b"denied")
    assert httpx.put(f"{endpoint}/{bucket}/anonymous", content=b"denied").status_code in (401, 403)
    other = bucket + "-other"
    client.create_bucket(Bucket=other)
    client.put_object(Bucket=other, Key="blocked", Body=b"other")
    response = client.get_object(Bucket=bucket, Key="blocked")
    with response["Body"] as body:
        assert body.read() == b"synthetic"


@pytest.mark.asyncio
async def test_concurrent_repeated_requests(storage: StorageFixture, tmp_path: Path) -> None:
    _, _, adapter, _ = storage
    source = tmp_path / "source"
    source.write_bytes(b"synthetic-concurrent" * 8192)

    async def roundtrip(index: int):
        key = f"concurrent/{index}"
        await adapter.put_object(key, source, "application/octet-stream")
        await adapter.put_object(key, source, "application/octet-stream")
        target = tmp_path / str(index)
        result = await adapter.download_to_file(key, target, max_bytes=source.stat().st_size)
        assert result.sha256 == sha256(source.read_bytes()).hexdigest()
        await adapter.delete_object(key)

    await asyncio.gather(*(roundtrip(i) for i in range(24)))


def test_restart_marker(storage: StorageFixture) -> None:
    # The runner restarts/recreates each server, then independently checks this marker.
    _, _, _, client = storage
    bucket = "closure-recovery"
    try:
        client.create_bucket(Bucket=bucket)
    except ClientError as error:
        assert error.response["Error"]["Code"] in ("BucketAlreadyOwnedByYou", "BucketAlreadyExists")
    client.put_object(
        Bucket=bucket,
        Key="synthetic/recovery",
        Body=b"synthetic-persistent-marker",
        ContentType="application/octet-stream",
        Metadata={"purpose": "recovery"},
    )


def test_network_error_is_bounded(tmp_path: Path) -> None:
    if os.environ.get("RUN_STORAGE_CANDIDATES") != "1":
        pytest.skip("explicit disposable storage rehearsal required")
    adapter = S3ObjectStorage(
        endpoint_url="http://127.0.0.1:59109", access_key=KEY, secret_key=SECRET, bucket="synthetic"
    )
    adapter._client = boto3.client(  # pyright: ignore[reportPrivateUsage, reportUnknownMemberType]
        "s3",
        endpoint_url="http://127.0.0.1:59109",
        aws_access_key_id=KEY,
        aws_secret_access_key=SECRET,
        config=Config(connect_timeout=0.1, read_timeout=0.1, retries={"total_max_attempts": 2}),
    )
    with pytest.raises(VideoMeasurementTransientError):
        asyncio.run(adapter.download_to_file("missing", tmp_path / "target", max_bytes=10))


@pytest.mark.asyncio
async def test_transient_connection_error_retries(storage: StorageFixture, tmp_path: Path) -> None:
    endpoint, bucket, adapter, client = storage
    client.put_object(Bucket=bucket, Key="retry", Body=b"synthetic-retry")
    attempts = 0

    def fail_once(**_kwargs: Any) -> None:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise EndpointConnectionError(endpoint_url=endpoint)

    client.meta.events.register("before-send.s3.GetObject", fail_once)
    try:
        target = tmp_path / "retry"
        result = await adapter.download_to_file("retry", target, max_bytes=1024)
        assert attempts == 2
        assert result.sha256 == sha256(b"synthetic-retry").hexdigest()
    finally:
        client.meta.events.unregister("before-send.s3.GetObject", fail_once)

from collections.abc import Iterator
from contextlib import closing, contextmanager
from typing import IO, TYPE_CHECKING, cast

import boto3
from boto3.s3.transfer import TransferConfig
from botocore.config import Config as BotoConfig
from botocore.exceptions import BotoCoreError, ClientError
from pydantic import SecretStr

from pgsafe.storage.base import ByteReader, ObjectNotFoundError, StorageError, check_key

if TYPE_CHECKING:
    from mypy_boto3_s3 import S3Client

MIB = 1024*1024

_TRANSFER = TransferConfig(
    multipart_threshold=16*MIB,
    multipart_chunksize=16*MIB,
    use_threads=False,
)

"""Build boto3 client for R2 with no network calls"""
def create_s3_client(endpoint_url: str, access_key: SecretStr, secret_key: SecretStr) -> S3Client:
    return boto3.client(
        "s3",
        region_name="auto",
        endpoint_url=endpoint_url,
        aws_access_key_id=access_key.get_secret_value(),
        aws_secret_access_key=secret_key.get_secret_value(),
        config=BotoConfig(
            retries={"mode": "standard", "max_attempts": 5},
            request_checksum_calculation="when_required",
            response_checksum_validation="when_required"
        )
    )

"""Stores each object in a bucket"""
class S3Storage:

    def __init__(self, client: S3Client, bucket: str, prefix: str = "") -> None:
        self._client = client
        self._bucket = bucket
        self._prefix = f"{prefix}/" if prefix else ""

    def put_stream(self, key: str, stream: ByteReader) -> None:
        full_key = self._full_key(key)
        body = cast("IO[bytes]", _FullReads(stream))
        with _storage_errors(key):
            self._client.upload_fileobj(body, self._bucket, full_key, Config=_TRANSFER)

    @contextmanager
    def get_stream(self, key: str) -> Iterator[ByteReader]:
        full_key = self._full_key(key)
        with _storage_errors(key):
            response = self._client.get_object(Bucket=self._bucket, Key=full_key)
            with closing(response["Body"]) as body:
                yield body

    def list(self, prefix: str = "") -> Iterator[str]:
        with _storage_errors(prefix):
            pages = self._client.get_paginator("list_objects_v2").paginate(
                Bucket=self._bucket, Prefix=self._prefix + prefix
            )
            for page in pages:
                for item in page.get("Contents", []):
                    yield item["Key"].removeprefix(self._prefix)

    def delete(self, key: str) -> None:
        full_key = self._full_key(key)
        with _storage_errors(key):
            self._client.delete_object(Bucket=self._bucket, Key=full_key)

    def exists(self, key: str) -> bool:
        full_key = self._full_key(key)
        try:
            with _storage_errors(key):
                self._client.head_object(Bucket=self._bucket, Key=full_key)
        except ObjectNotFoundError:
            return False
        return True

    def _full_key(self, key: str) -> str:
        return self._prefix + check_key(key)


"""Turn boto3's errors into ours, so callers never need to know about boto3."""
@contextmanager
def _storage_errors(key: str) -> Iterator[None]:
    try:
        yield
    except ClientError as error:
        if error.response.get("Error", {}).get("Code") in {"NoSuchKey", "404"}:
            raise ObjectNotFoundError(key) from error
        raise StorageError(str(error)) from error
    except BotoCoreError as error:
        raise StorageError(str(error)) from error


"""Makes every read return exactly `size` bytes, except at the end.

    A pipe often returns less than you ask for. boto3 would take that as the end of
    the file, and R2 needs all parts except the last to be the same size.
    """
class _FullReads:

    def __init__(self, stream: ByteReader) -> None:
        self._stream = stream

    def read(self, size: int = -1, /) -> bytes:
        chunks = []
        remaining = size if size >= 0 else None
        while remaining is None or remaining > 0:
            chunk = self._stream.read(MIB if remaining is None else min(remaining, MIB))
            if not chunk:
                break
            chunks.append(chunk)
            if remaining is not None:
                remaining -= len(chunk)
        return b"".join(chunks)
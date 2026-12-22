"""The storage contract: every backend must pass every test that uses `storage`."""

import io
from collections.abc import Iterator
from pathlib import Path
from typing import TYPE_CHECKING

import boto3
import pytest
from botocore.exceptions import EndpointConnectionError
from moto import mock_aws
from pydantic import SecretStr

from pgsafe.config import ConfigError, StoreConfig
from pgsafe.storage import create_storage
from pgsafe.storage.base import ObjectNotFoundError, Storage, StorageError
from pgsafe.storage.local import LocalStorage
from pgsafe.storage.r2 import S3Storage, create_s3_client

if TYPE_CHECKING:
    from mypy_boto3_s3 import S3Client

KEY = "shop/20261222T083000Z.dump"
BUCKET = "backups"


@pytest.fixture
def s3_client() -> Iterator[S3Client]:
    """A client for moto's in-memory S3. Nothing leaves this machine."""
    with mock_aws():
        # moto can't create a bucket in R2's "auto" region, so use a plain client for that.
        boto3.client("s3", region_name="us-east-1").create_bucket(Bucket=BUCKET)
        yield create_s3_client("https://s3.amazonaws.com", SecretStr("test"), SecretStr("test"))


@pytest.fixture(params=["local", "s3"])
def storage(request: pytest.FixtureRequest, tmp_path: Path) -> Storage:
    match request.param:
        case "local":
            return LocalStorage(tmp_path / "backups")
        case "s3":
            return S3Storage(request.getfixturevalue("s3_client"), BUCKET, "prod")
        case other:
            raise AssertionError(f"unknown backend {other}")


class PipeLikeReader:
    """Behaves like a pipe: can't seek, returns short reads, and may break midway."""

    def __init__(self, data: bytes, fail_at: int | None = None) -> None:
        self._data = io.BytesIO(data)
        self._fail_at = fail_at

    def read(self, size: int = -1, /) -> bytes:
        assert size > 0, "the backend tried to read the whole stream into memory"
        if self._fail_at is not None and self._data.tell() >= self._fail_at:
            raise RuntimeError("pg_dump died")
        return self._data.read(min(size, 50_000))


def put(storage: Storage, key: str, data: bytes) -> None:
    storage.put_stream(key, io.BytesIO(data))


def get(storage: Storage, key: str) -> bytes:
    with storage.get_stream(key) as stream:
        return stream.read()


@pytest.mark.parametrize("data", [b"", b"hello", bytes(range(256))])
def test_round_trip(storage: Storage, data: bytes) -> None:
    put(storage, KEY, data)

    assert get(storage, KEY) == data


def test_large_stream_is_copied_in_chunks(storage: Storage) -> None:
    data = bytes(range(256)) * 80_000  # about 20 MB, enough for a multipart upload

    storage.put_stream(KEY, PipeLikeReader(data))

    assert get(storage, KEY) == data


def test_get_stream_reads_in_chunks(storage: Storage) -> None:
    put(storage, KEY, b"abcdef")

    with storage.get_stream(KEY) as stream:
        assert [stream.read(4), stream.read(4), stream.read(4)] == [b"abcd", b"ef", b""]


def test_put_replaces_existing_object(storage: Storage) -> None:
    put(storage, KEY, b"a longer old value")
    put(storage, KEY, b"new")

    assert get(storage, KEY) == b"new"


@pytest.mark.parametrize("fail_at", [0, 100_000, 15_000_000])
def test_failed_put_leaves_nothing_behind(storage: Storage, fail_at: int) -> None:
    with pytest.raises(RuntimeError, match="pg_dump died"):
        storage.put_stream(KEY, PipeLikeReader(bytes(20_000_000), fail_at))

    assert not storage.exists(KEY)
    assert list(storage.list()) == []


def test_failed_put_keeps_the_old_object(storage: Storage) -> None:
    put(storage, KEY, b"old")

    with pytest.raises(RuntimeError, match="pg_dump died"):
        storage.put_stream(KEY, PipeLikeReader(bytes(200_000), fail_at=100_000))

    assert get(storage, KEY) == b"old"


def test_get_missing_object(storage: Storage) -> None:
    with pytest.raises(ObjectNotFoundError), storage.get_stream(KEY):
        pass


def test_exists(storage: Storage) -> None:
    assert not storage.exists(KEY)

    put(storage, KEY, b"x")

    assert storage.exists(KEY)
    assert not storage.exists("shop")  # a "folder" is not an object


def test_delete_is_safe_to_repeat(storage: Storage) -> None:
    put(storage, KEY, b"x")

    storage.delete(KEY)
    storage.delete(KEY)

    assert not storage.exists(KEY)


def test_list_is_sorted_and_filtered_by_prefix(storage: Storage) -> None:
    for key in ["shop/b", "shop/a", "shop-eu/a", "users/a"]:
        put(storage, key, b"x")

    assert list(storage.list()) == ["shop-eu/a", "shop/a", "shop/b", "users/a"]
    assert list(storage.list("shop/")) == ["shop/a", "shop/b"]
    assert list(storage.list("nothing/")) == []


def test_list_empty_storage(storage: Storage) -> None:
    assert list(storage.list()) == []


@pytest.mark.parametrize("key", ["", "/etc/passwd", "../x", "shop/../../x", "shop//x", ".hidden"])
def test_unsafe_keys_are_rejected(storage: Storage, key: str) -> None:
    with pytest.raises(ValueError, match="Invalid key"):
        put(storage, key, b"x")
    with pytest.raises(ValueError, match="Invalid key"):
        storage.delete(key)


# Only for LocalStorage: these look at the files on disk.


def test_local_failed_put_removes_the_temporary_file(tmp_path: Path) -> None:
    with pytest.raises(RuntimeError, match="pg_dump died"):
        LocalStorage(tmp_path).put_stream(KEY, PipeLikeReader(bytes(200_000), fail_at=100_000))

    assert [path for path in tmp_path.rglob("*") if path.is_file()] == []


def test_local_list_ignores_unfinished_uploads(tmp_path: Path) -> None:
    storage = LocalStorage(tmp_path)
    put(storage, "shop/done", b"x")
    (tmp_path / "shop" / ".abc123.tmp").write_bytes(b"half")

    assert list(storage.list()) == ["shop/done"]


# Only for S3Storage: these look at the bucket, or at how errors are reported.


def test_s3_keys_go_below_the_prefix(s3_client: S3Client) -> None:
    put(S3Storage(s3_client, BUCKET, "prod"), "shop/a", b"x")
    put(S3Storage(s3_client, BUCKET, "prod2"), "shop/b", b"x")

    assert list(S3Storage(s3_client, BUCKET).list()) == ["prod/shop/a", "prod2/shop/b"]
    assert list(S3Storage(s3_client, BUCKET, "prod").list()) == ["shop/a"]


def test_s3_large_upload_uses_equal_parts(s3_client: S3Client) -> None:
    S3Storage(s3_client, BUCKET).put_stream(KEY, PipeLikeReader(bytes(40_000_000)))

    sizes = [
        s3_client.head_object(Bucket=BUCKET, Key=KEY, PartNumber=number)["ContentLength"]
        for number in (1, 2, 3)
    ]
    assert sizes == [16 * 1024 * 1024, 16 * 1024 * 1024, 40_000_000 - 32 * 1024 * 1024]


def test_s3_failed_upload_is_aborted(s3_client: S3Client) -> None:
    with pytest.raises(RuntimeError, match="pg_dump died"):
        S3Storage(s3_client, BUCKET).put_stream(
            KEY, PipeLikeReader(bytes(40_000_000), fail_at=20_000_000)
        )

    assert s3_client.list_multipart_uploads(Bucket=BUCKET).get("Uploads", []) == []


def test_s3_lists_more_than_one_page(s3_client: S3Client) -> None:
    storage = S3Storage(s3_client, BUCKET)
    for number in range(1001):  # a page holds 1000
        put(storage, f"shop/{number:04}", b"")

    assert len(list(storage.list("shop/"))) == 1001


def test_s3_missing_bucket_is_an_error_not_a_missing_object(s3_client: S3Client) -> None:
    storage = S3Storage(s3_client, "no-such-bucket")

    with pytest.raises(StorageError, match="NoSuchBucket"):
        put(storage, KEY, b"x")
    with pytest.raises(StorageError, match="NoSuchBucket"):
        list(storage.list())


def test_s3_network_failure_is_a_storage_error(
    s3_client: S3Client, monkeypatch: pytest.MonkeyPatch
) -> None:
    def no_network(**_: object) -> None:
        raise EndpointConnectionError(endpoint_url="https://example.com")

    monkeypatch.setattr(s3_client, "delete_object", no_network)

    with pytest.raises(StorageError, match="Could not connect"):
        S3Storage(s3_client, BUCKET).delete(KEY)


# create_storage picks the backend from the config.

R2_CONFIG = StoreConfig.model_validate(
    {
        "r2": {
            "endpoint_url": "https://abc.r2.cloudflarestorage.com",
            "bucket": BUCKET,
            "access_key_env": "R2_ACCESS_KEY_ID",
            "secret_key_env": "R2_SECRET_ACCESS_KEY",
        }
    }
)


def test_create_local_storage(tmp_path: Path) -> None:
    config = StoreConfig.model_validate({"local": {"path": str(tmp_path)}})

    assert isinstance(create_storage(config, {}), LocalStorage)


def test_create_r2_storage() -> None:
    env = {"R2_ACCESS_KEY_ID": "id", "R2_SECRET_ACCESS_KEY": "secret"}

    assert isinstance(create_storage(R2_CONFIG, env), S3Storage)


def test_create_r2_storage_without_secrets() -> None:
    with pytest.raises(ConfigError, match="R2_ACCESS_KEY_ID"):
        create_storage(R2_CONFIG, {})

def test_s3_region_ignores_the_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AWS_DEFAULT_REGION", "ap-south-1")

    client = create_s3_client("https://r2.example.com", SecretStr("test"), SecretStr("test"))

    assert client.meta.region_name == "auto"
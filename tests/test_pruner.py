import io
from datetime import UTC, datetime
from pathlib import Path

import pytest

from pgsafe.config import RetentionConfig
from pgsafe.manifest import ManifestError
from pgsafe.pruner import prune_database
from pgsafe.storage.base import StorageError
from pgsafe.storage.local import LocalStorage
from test_verifier import store_backup

POLICY = RetentionConfig(keep_last=1)
NOW = datetime(2026, 12, 22, 12, 0, tzinfo=UTC)

@pytest.fixture
def storage(tmp_path: Path) -> LocalStorage:
    return LocalStorage(tmp_path / "backups")

def put(storage: LocalStorage, key: str) -> str:
    storage.put_stream(key, io.BytesIO(b"data"))
    return key

def test_expired_backups_are_deleted_completely(storage: LocalStorage) -> None:
    old = store_backup(storage, created_at="2026-12-20T08:00:00Z", encrypted=True)
    new = store_backup(storage, created_at="2026-12-21T08:00:00Z")
    other = store_backup(storage, db="shop-eu", created_at="2026-12-01T08:00:00Z")

    result = prune_database(storage, "shop", POLICY, NOW)

    assert result.expired == (old.dump_key,)
    assert result.kept == 1
    assert set(storage.list()) == {new.dump_key, new.key, other.dump_key, other.key}

def test_dry_run_deletes_nothing(storage: LocalStorage) -> None:
    old = store_backup(storage, created_at="2026-12-20T08:00:00Z")
    store_backup(storage, created_at="2026-12-21T08:00:00Z")
    unfinished = put(storage, "shop/20261201T000000Z.dump")
    before = list(storage.list())

    result = prune_database(storage, "shop", POLICY, NOW, dry_run=True)

    assert (result.expired, result.unfinished) == ((old.dump_key,), (unfinished,))
    assert list(storage.list()) == before

@pytest.mark.parametrize(
    ("key", "deleted"),
    [
        ("shop/20261221T115959Z.dump", True),
        ("shop/20261221T115959Z.dump.age", True),
        ("shop/20261221T120000Z.dump", False),  # exactly one day old
        ("shop/20261222T115959Z.dump", False),  # may still be uploading
        ("shop/20261399T000000Z.dump", False),  # not a date
        ("shop/notes.txt", False),
        ("shop/copies/20260101T000000Z.dump", False),
        ("shop-eu/20260101T000000Z.dump", False),  # another database
    ],
)
def test_unfinished_dumps(storage: LocalStorage, key: str, deleted: bool) -> None:
    put(storage, key)

    prune_database(storage, "shop", POLICY, NOW)

    assert storage.exists(key) is not deleted

def test_old_backup_with_a_manifest_is_not_unfinished(storage: LocalStorage) -> None:
    store_backup(storage, created_at="2026-01-01T00:00:00Z")

    assert prune_database(storage, "shop", POLICY, NOW).unfinished == ()

def test_damaged_manifest_stops_everything(storage: LocalStorage) -> None:
    store_backup(storage, created_at="2026-12-20T08:00:00Z")
    store_backup(storage, created_at="2026-12-21T08:00:00Z")
    storage.put_stream("shop/20261219T080000Z.dump.manifest.json", io.BytesIO(b"{}"))
    before = list(storage.list())

    with pytest.raises(ManifestError, match="is damaged"):
        prune_database(storage, "shop", POLICY, NOW)

    assert list(storage.list()) == before

def test_interrupted_prune_is_finished_by_the_next_one(tmp_path: Path) -> None:
    class BrokenStorage(LocalStorage):
        def delete(self, key: str) -> None:
            if key.endswith(".dump"):
                raise StorageError("connection lost")
            super().delete(key)

    folder = tmp_path / "backups"
    old = store_backup(LocalStorage(folder), created_at="2026-12-20T08:00:00Z")
    new = store_backup(LocalStorage(folder), created_at="2026-12-21T08:00:00Z")

    with pytest.raises(StorageError):
        prune_database(BrokenStorage(folder), "shop", POLICY, NOW)
    assert not LocalStorage(folder).exists(old.key)

    result = prune_database(LocalStorage(folder), "shop", POLICY, NOW)
    assert result.unfinished == (old.dump_key,)
    assert set(LocalStorage(folder).list()) == {new.dump_key, new.key}
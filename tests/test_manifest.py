import io
import json
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from pgsafe.manifest import (
    CheckResult,
    Manifest,
    ManifestError,
    Verification,
    latest_manifest,
    list_manifests,
    read_manifest,
    write_manifest,
)
from pgsafe.storage.base import ObjectNotFoundError
from pgsafe.storage.local import LocalStorage

CREATED_AT = datetime(2026, 12, 22, 8, 30, tzinfo=UTC)

def make_manifest(**changes: Any) -> Manifest:
    fields: dict[str, Any] = {
        "db": "shop",
        "server_version": "17.2",
        "created_at": CREATED_AT,
        "size_bytes": 1234,
        "sha256": "a" * 64,
        "encrypted": False,
        "pgsafe_version": "0.1.0",
    }
    return Manifest(**(fields | changes))

@pytest.fixture
def storage(tmp_path: Path) -> LocalStorage:
    return LocalStorage(tmp_path)

def test_keys() -> None:
    manifest = make_manifest()

    assert manifest.dump_key == "shop/20261222T083000Z.dump"
    assert manifest.key == "shop/20261222T083000Z.dump.manifest.json"

def test_encrypted_key() -> None:
    assert make_manifest(encrypted=True).dump_key == "shop/20261222T083000Z.dump.age"

def test_keys_use_utc() -> None:
    india = timezone(timedelta(hours=5, minutes=30))
    manifest = make_manifest(created_at=datetime(2026, 12, 22, 14, 0, tzinfo=india))

    assert manifest.dump_key == "shop/20261222T083000Z.dump"

def test_time_without_a_zone_is_rejected() -> None:
    with pytest.raises(ValidationError):
        make_manifest(created_at=datetime(2026, 12, 22, 8, 30))

def test_round_trip(storage: LocalStorage) -> None:
    manifest = make_manifest(
        created_at=CREATED_AT.replace(microsecond=123456),
        verification=Verification(
            status="passed",
            checks=(CheckResult(name="has-orders", passed=True),),
            duration_seconds=1.5,
        ),
    )

    write_manifest(storage, manifest)

    assert read_manifest(storage, manifest.key) == manifest

def test_new_backup_is_not_verified_yet() -> None:
    assert make_manifest().verification.status == "pending"

def test_unknown_fields_from_a_newer_version_are_ignored(storage: LocalStorage) -> None:
    manifest = make_manifest()
    data = json.loads(manifest.model_dump_json()) | {"added_later": 1}
    storage.put_stream(manifest.key, io.BytesIO(json.dumps(data).encode()))

    assert read_manifest(storage, manifest.key) == manifest

@pytest.mark.parametrize("data", [b"", b"{", b"{}"])
def test_damaged_manifest(storage: LocalStorage, data: bytes) -> None:
    key = make_manifest().key
    storage.put_stream(key, io.BytesIO(data))

    with pytest.raises(ManifestError, match="is damaged"):
        read_manifest(storage, key)

def test_manifest_in_the_wrong_place(storage: LocalStorage) -> None:
    data = make_manifest().model_dump_json().encode()
    storage.put_stream("users/20261222T083000Z.dump.manifest.json", io.BytesIO(data))

    with pytest.raises(ManifestError, match="different backup"):
        read_manifest(storage, "users/20261222T083000Z.dump.manifest.json")

def test_missing_manifest(storage: LocalStorage) -> None:
    with pytest.raises(ObjectNotFoundError):
        read_manifest(storage, make_manifest().key)

def test_list_is_oldest_first_and_can_be_limited_to_one_db(storage: LocalStorage) -> None:
    newer = make_manifest(created_at=CREATED_AT + timedelta(days=1))
    older = make_manifest()
    other = make_manifest(db="shop-eu")
    for manifest in (newer, older, other):
        write_manifest(storage, manifest)

    assert list(list_manifests(storage, "shop")) == [older, newer]
    assert list(list_manifests(storage)) == [other, older, newer]

def test_list_ignores_a_dump_without_a_manifest(storage: LocalStorage) -> None:
    storage.put_stream(make_manifest().dump_key, io.BytesIO(b"half a backup"))

    assert list(list_manifests(storage)) == []

def test_latest_manifest(storage: LocalStorage) -> None:
    newest = make_manifest(created_at=CREATED_AT + timedelta(days=1))
    write_manifest(storage, newest)
    write_manifest(storage, make_manifest(encrypted=True))
    write_manifest(storage, make_manifest(db="shop-2", created_at=CREATED_AT + timedelta(days=2)))
    # A damaged old manifest and a dump without a manifest must not get in the way.
    storage.put_stream("shop/20250101T000000Z.dump.manifest.json", io.BytesIO(b"{}"))
    storage.put_stream("shop/20270101T000000Z.dump", io.BytesIO(b"unfinished"))

    assert latest_manifest(storage, "shop") == newest
    assert latest_manifest(storage, "blog") is None
import io
from collections.abc import Iterator
from datetime import UTC, datetime
from typing import Annotated, Literal

from pydantic import AfterValidator, AwareDatetime, BaseModel, ConfigDict, Field, ValidationError

from pgsafe.config import Slug
from pgsafe.storage.base import Storage

MANIFEST_SUFFIX = ".manifest.json"


"""A manifest exists but can't be trusted."""
class ManifestError(Exception):
    pass

def _to_utc_seconds(value: datetime) -> datetime:
    return value.astimezone(UTC).replace(microsecond=0)

UtcSeconds = Annotated[AwareDatetime, AfterValidator(_to_utc_seconds)]

"""Read-only. Unknown fields are ignored, so older versions can read newer manifests."""
class _Record(BaseModel):
    model_config = ConfigDict(frozen=True, extra="ignore")

"""The outcome of one configured SQL check."""
class CheckResult(_Record):
    name: str
    passed: bool


"""Whether this backup has been restored and checked."""
class Verification(_Record):
    status: Literal["pending", "passed", "failed"] = "pending"
    checks: tuple[CheckResult, ...] = ()
    duration_seconds: float | None = None


"""Everything we know about one finished backup.

    `size_bytes` and `sha256` describe the dump before encryption.
    """
class Manifest(_Record):
    db: Slug
    server_version: str
    created_at: UtcSeconds
    size_bytes: int = Field(ge=0)
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    encrypted: bool
    pgsafe_version: str
    verification: Verification = Verification()

    """Where the dump itself is stored."""
    @property
    def dump_key(self) -> str:
        return make_dump_key(self.db, self.created_at, self.encrypted)

    """Where this manifest is stored."""
    @property
    def key(self) -> str:
        return self.dump_key + MANIFEST_SUFFIX

"""Build a key like `shop/20261222T083000Z.dump`, plus `.age` if encrypted."""
def make_dump_key(db: str, created_at: datetime, encrypted: bool) -> str:
    timestamp = created_at.astimezone(UTC).strftime("%Y%m%dT%H%M%SZ")
    return f"{db}/{timestamp}.dump{'.age' if encrypted else ''}"

"""Store the manifest, replacing any earlier version of it."""
def write_manifest(storage: Storage, manifest: Manifest) -> None:
    data = manifest.model_dump_json(indent=2).encode()
    storage.put_stream(manifest.key, io.BytesIO(data))


"""Load one manifest, or raise ManifestError if it is damaged or in the wrong place."""
def read_manifest(storage: Storage, key: str) -> Manifest:
    with storage.get_stream(key) as stream:
        data = stream.read()
    try:
        manifest = Manifest.model_validate_json(data)
    except ValidationError as error:
        raise ManifestError(f"{key} is damaged: {error.error_count()} invalid field(s)") from error
    if manifest.key != key:
        raise ManifestError(f"{key} describes a different backup: {manifest.dump_key}")
    return manifest


"""Yield the manifests of one database, or of all of them, oldest first per database."""
def list_manifests(storage: Storage, db: str | None = None) -> Iterator[Manifest]:
    for key in storage.list(f"{db}/" if db else ""):
        if key.endswith(MANIFEST_SUFFIX):
            yield read_manifest(storage, key)

"""Load the newest manifest of one database, or None if it has no finished backup.
    Reads only that one, so damage to an old manifest can't get in the way.
    """
def latest_manifest(storage: Storage, db: str) -> Manifest | None:
    keys = (key for key in storage.list(f"{db}/") if key.endswith(MANIFEST_SUFFIX))
    newest = max(keys, default=None)
    return read_manifest(storage, newest) if newest else None
import re
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from pgsafe.config import RetentionConfig
from pgsafe.manifest import MANIFEST_SUFFIX, read_manifest
from pgsafe.retention import select_expired
from pgsafe.storage.base import Storage

UNFINISHED_AFTER = timedelta(days=1)

"""What was deleted, or would be in a dry run. Holds the keys of the dumps."""
@dataclass(frozen=True)
class PruneResult:
    expired: tuple[str, ...]
    unfinished: tuple[str, ...]
    kept: int

"""Delete the expired and unfinished backups of one database.
    A damaged manifest stops it before anything is deleted.
    """
def prune_database(
    storage: Storage,
    db: str,
    policy: RetentionConfig,
    now: datetime | None = None,
    dry_run: bool = False,
) -> PruneResult:
    keys = set(storage.list(f"{db}/"))
    manifests = [read_manifest(storage, key) for key in sorted(keys) if _is_manifest(key)]
    expired = select_expired(manifests, policy)
    limit = (now or datetime.now(UTC)) - UNFINISHED_AFTER
    unfinished = [key for key in sorted(keys) if _is_unfinished(key, keys, limit)]

    if not dry_run:
        for manifest in expired:
            storage.delete(manifest.key)
            storage.delete(manifest.dump_key)
        for key in unfinished:
            storage.delete(key)
    return PruneResult(
        expired=tuple(manifest.dump_key for manifest in expired),
        unfinished=tuple(unfinished),
        kept=len(manifests) - len(expired),
    )

def _is_manifest(key: str) -> bool:
    return key.endswith(MANIFEST_SUFFIX)

"""Whether this is a dump without a manifest from before `limit`.
    A younger one may still be uploading. Files that aren't ours never match.
    """
def _is_unfinished(key: str, keys: set[str], limit: datetime) -> bool:
    match = re.fullmatch(r"[^/]+/(\d{8}T\d{6})Z\.dump(\.age)?", key)
    if match is None or key + MANIFEST_SUFFIX in keys:
        return False
    try:
        created_at = datetime.strptime(match[1], "%Y%m%dT%H%M%S").replace(tzinfo=UTC)
    except ValueError:
        return False
    return created_at < limit
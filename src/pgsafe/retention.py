from collections import defaultdict
from collections.abc import Callable, Hashable, Iterable
from datetime import datetime

from pgsafe.config import RetentionConfig
from pgsafe.manifest import Manifest

"""Return the backups that the policy no longer keeps, oldest first.
    Every database is judged on its own. Nothing here depends on today's date, so
    backups don't expire just because new ones stopped arriving.
    """
def select_expired(manifests: Iterable[Manifest], policy: RetentionConfig) -> list[Manifest]:
    by_db: dict[str, list[Manifest]] = defaultdict(list)
    for manifest in manifests:
        by_db[manifest.db].append(manifest)

    expired: list[Manifest] = []
    for backups in by_db.values():
        backups.sort(key=lambda manifest: manifest.created_at, reverse=True)
        kept = _select_kept(backups, policy)
        expired.extend(manifest for manifest in backups if manifest.key not in kept)
    return sorted(expired, key=lambda manifest: manifest.created_at)

"""Return the keys to keep. `backups` must be of one database, newest first."""
def _select_kept(backups: list[Manifest], policy: RetentionConfig) -> set[str]:
    # A failed backup never takes the place of one that may be good.
    usable = [manifest for manifest in backups if manifest.verification.status != "failed"]
    kept = usable[: policy.keep_last]
    kept += _newest_per_period(usable, policy.keep_daily, lambda time: time.date())
    kept += _newest_per_period(usable, policy.keep_weekly, lambda time: time.isocalendar()[:2])
    kept += _newest_per_period(usable, policy.keep_monthly, lambda time: (time.year, time.month))

    passed = [manifest for manifest in usable if manifest.verification.status == "passed"]
    kept += passed[:1]
    # Failed backups stay until a newer one passes: the verify server may be at fault.
    kept += [
        manifest
        for manifest in backups
        if manifest.verification.status == "failed"
        and (not passed or manifest.created_at > passed[0].created_at)
    ]
    return {manifest.key for manifest in kept}

"""Return the newest backup of each of the last `count` periods that have one."""
def _newest_per_period(
    backups: list[Manifest], count: int, period: Callable[[datetime], Hashable]
) -> list[Manifest]:
    newest: dict[Hashable, Manifest] = {}
    for manifest in backups:
        newest.setdefault(period(manifest.created_at), manifest)
    return list(newest.values())[:count]
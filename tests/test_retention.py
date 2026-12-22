from datetime import UTC, date, datetime, timedelta

import pytest

from pgsafe.config import RetentionConfig
from pgsafe.manifest import Manifest, Verification
from pgsafe.retention import select_expired
from test_manifest import make_manifest

"""Make one manifest per item: `12-22`, `2025-12-22` or `12-22T08`, plus `!` if it
    failed verification or `+` if it passed. The default year is 2026, the default hour 0.
    """
def backups(text: str, db: str = "shop") -> list[Manifest]:
    manifests = []
    for item in text.split():
        status = {"!": "failed", "+": "passed"}.get(item[-1], "pending")
        day, _, hour = item.rstrip("!+").partition("T")
        full_day = day if len(day) == 10 else f"2026-{day}"
        created_at = datetime.fromisoformat(full_day).replace(hour=int(hour or 0), tzinfo=UTC)
        verification = Verification.model_validate({"status": status})
        manifests.append(make_manifest(db=db, created_at=created_at, verification=verification))
    return manifests

@pytest.mark.parametrize(
    ("policy", "given", "kept"),
    [
        pytest.param({"keep_last": 3}, "", "", id="nothing"),
        pytest.param({"keep_last": 3}, "12-21 12-22", "12-21 12-22", id="fewer-than-the-limit"),
        pytest.param({"keep_last": 2}, "12-22 12-20 12-21", "12-21 12-22", id="last-any-order"),
        pytest.param(
            {"keep_last": 1, "keep_daily": 2},
            "12-20T08 12-21T08 12-21T20 12-22T08 12-22T20",
            "12-21T20 12-22T20",
            id="daily-keeps-the-newest-of-a-day",
        ),
        pytest.param(
            {"keep_last": 1, "keep_daily": 3},
            "12-01 12-02 12-10 12-22",
            "12-02 12-10 12-22",
            id="days-without-a-backup-do-not-count",
        ),
        pytest.param(
            {"keep_last": 1, "keep_weekly": 2},
            "12-13 12-14 12-20 12-21 12-22",  # 12-14 and 12-21 are Mondays
            "12-20 12-22",
            id="weeks-start-on-monday",
        ),
        pytest.param(
            {"keep_last": 1, "keep_weekly": 2},
            "2026-12-27 2026-12-31 2027-01-03",  # the last two are in the same week
            "2026-12-27 2027-01-03",
            id="week-across-new-year",
        ),
        pytest.param(
            {"keep_last": 1, "keep_monthly": 2},
            "2025-12-31 2026-11-05 2026-11-30 2026-12-22",
            "2026-11-30 2026-12-22",
            id="monthly",
        ),
        pytest.param(
            {"keep_last": 1, "keep_monthly": 2},
            "2025-12-22 2026-12-22",
            "2025-12-22 2026-12-22",
            id="same-month-of-another-year",
        ),
        pytest.param(
            {"keep_last": 2, "keep_daily": 3, "keep_monthly": 2},
            "11-29 11-30 12-20 12-21 12-22T08 12-22T20",
            "11-30 12-20 12-21 12-22T08 12-22T20",
            id="rules-overlap-and-add-up",
        ),
        pytest.param(
            {"keep_last": 1}, "12-20+ 12-21+ 12-22", "12-21+ 12-22", id="newest-verified-is-safe"
        ),
        pytest.param(
            {"keep_last": 2},
            "12-19+ 12-20+ 12-21! 12-22+",
            "12-20+ 12-22+",
            id="failed-takes-no-place-and-goes-once-a-newer-one-passed",
        ),
        pytest.param(
            {"keep_last": 1},
            "12-19+ 12-20! 12-21! 12-22!",
            "12-19+ 12-20! 12-21! 12-22!",
            id="failed-stays-until-a-newer-one-passes",
        ),
        pytest.param({"keep_last": 1}, "12-21! 12-22!", "12-21! 12-22!", id="only-failed"),
    ],
)
def test_what_is_kept(policy: dict[str, int], given: str, kept: str) -> None:
    manifests = backups(given)

    expired = select_expired(manifests, RetentionConfig(**policy))

    assert [manifest for manifest in manifests if manifest not in expired] == [
        manifest for manifest in manifests if manifest in backups(kept)
    ]
    assert len(expired) == len(manifests) - len(backups(kept))

def test_databases_do_not_affect_each_other() -> None:
    shop, blog = backups("12-20 12-21"), backups("12-01 12-02", db="blog")

    assert select_expired([*shop, *blog], RetentionConfig(keep_last=1)) == [blog[0], shop[0]]

"""Pruning every day must end with the same backups as pruning once at the end."""
def test_daily_pruning_never_loses_a_future_weekly_or_monthly() -> None:
    policy = RetentionConfig(keep_last=3, keep_daily=7, keep_weekly=4, keep_monthly=6)
    every_day = [
        backups(f"{date(2026, 1, 1) + timedelta(days=day)}")[0] for day in range(400)
    ]

    remaining: list[Manifest] = []
    for manifest in every_day:
        remaining.append(manifest)
        expired = select_expired(remaining, policy)
        remaining = [backup for backup in remaining if backup not in expired]

    expired_at_once = select_expired(every_day, policy)
    assert remaining == [backup for backup in every_day if backup not in expired_at_once]
    assert len({backup.created_at.month for backup in remaining}) == 6
from io import BytesIO
from pathlib import Path
from typing import Any

import pytest
import yaml
from pydantic import SecretStr

from pgsafe import cli
from pgsafe.cli import ExitCode, app
from pgsafe.storage.local import LocalStorage
from test_cli import fake_tools, runner, storage, write_config, write_verify_config
from test_dumper import FakeTools
from test_verifier import FakeServer, fake_server, store_backup

__all__ = ["fake_server", "fake_tools", "storage"]  # fixtures, so pytest needs them here

def test_prune_dry_run_then_for_real(storage: LocalStorage, tmp_path: Path) -> None:
    old = store_backup(storage, created_at="2026-12-20T08:30:00Z")
    new = store_backup(storage, created_at="2026-12-21T08:30:00Z")
    storage.put_stream("shop/20260101T000000Z.dump", BytesIO(b"unfinished"))
    config = write_config(tmp_path, retention={"keep_last": 1})

    preview = runner.invoke(app, ["prune", "-c", config, "--dry-run"])
    assert preview.exit_code == ExitCode.OK
    assert preview.output.splitlines() == [
        f"shop: would delete {old.dump_key}",
        "shop: would delete shop/20260101T000000Z.dump (unfinished)",
        "shop: would delete 2, kept 1",
    ]
    assert storage.exists(old.dump_key)

    result = runner.invoke(app, ["prune", "-c", config])
    assert result.exit_code == ExitCode.OK
    assert "shop: deleted 2, kept 1" in result.output
    assert list(storage.list()) == [new.dump_key, new.key]

def test_prune_continues_after_a_failure(storage: LocalStorage, tmp_path: Path) -> None:
    storage.put_stream("broken/20261221T083000Z.dump.manifest.json", BytesIO(b"{}"))
    store_backup(storage)

    config = write_config(tmp_path, databases=("broken", "shop"))
    result = runner.invoke(app, ["prune", "-c", config])

    assert result.exit_code == ExitCode.BACKUP_FAILED
    assert "broken: FAILED: broken/20261221T083000Z.dump.manifest.json is damaged" in result.stderr
    assert "shop: deleted 0, kept 1" in result.stdout

"""Records notifications instead of sending them. `problem` makes them fail."""
class FakeNotifier:
    def __init__(self) -> None:
        self.failures: list[str] = []
        self.heartbeats = 0
        self.problem: str | None = None

    def send_failure(self, webhook: SecretStr, message: str) -> str | None:
        self.failures.append(message)
        return self.problem

    def send_heartbeat(self, heartbeat: SecretStr) -> str | None:
        self.heartbeats += 1
        return self.problem

@pytest.fixture
def notifier(monkeypatch: pytest.MonkeyPatch) -> FakeNotifier:
    fake = FakeNotifier()
    monkeypatch.setattr(cli, "send_failure", fake.send_failure)
    monkeypatch.setattr(cli, "send_heartbeat", fake.send_heartbeat)
    monkeypatch.setenv("WEBHOOK_URL", "https://discord.com/api/webhooks/1/token123")
    monkeypatch.setenv("HEARTBEAT_URL", "https://ping.example.com/token123")
    return fake

"""Run `pgsafe run` with a verify server, a check and notifications."""
def run(tmp_path: Path, *databases: str, **changes: Any) -> Any:
    file = Path(write_verify_config(tmp_path, databases or ("shop",)))
    config = yaml.safe_load(file.read_text(encoding="utf-8"))
    config["notify"] = {"webhook_url_env": "WEBHOOK_URL", "heartbeat_url_env": "HEARTBEAT_URL"}
    file.write_text(yaml.safe_dump(config | changes), encoding="utf-8")
    return runner.invoke(app, ["run", "--config", str(file)])

# fake_server comes after fake_tools in these tests, so that its psql is found first.

def test_run_does_everything(
    fake_tools: FakeTools,
    fake_server: FakeServer,
    storage: LocalStorage,
    notifier: FakeNotifier,
    tmp_path: Path,
) -> None:
    old = store_backup(storage, created_at="2020-01-01T00:00:00Z")

    result = run(tmp_path, retention={"keep_last": 1})

    assert result.exit_code == ExitCode.OK
    line, summary = result.stdout.splitlines()
    assert line.startswith("shop: ok, 5 B, verified, deleted 1, kept 1, shop/")
    assert summary.startswith("pgsafe run: 1 of 1 databases ok in ")
    assert result.stderr == ""
    assert not storage.exists(old.dump_key)
    assert (notifier.heartbeats, notifier.failures) == (1, [])

def test_run_continues_past_a_failed_database(
    fake_tools: FakeTools,
    fake_server: FakeServer,
    storage: LocalStorage,
    notifier: FakeNotifier,
    tmp_path: Path,
) -> None:
    fake_tools.dump('if [ "$PGDATABASE" = broken ]; then echo oops >&2; exit 1; fi; echo data')
    kept = [
        store_backup(storage, db="broken", created_at=f"2020-01-0{day}T00:00:00Z")
        for day in (1, 2, 3, 4)
    ]

    result = run(tmp_path, "broken", "shop")

    assert result.exit_code == ExitCode.BACKUP_FAILED
    assert "shop: ok" in result.stdout
    assert "pgsafe run: 1 of 2 databases ok" in result.stderr
    assert "failed: broken (backup)" in result.stderr
    # Without a good new backup, no old one is deleted.
    assert all(storage.exists(manifest.dump_key) for manifest in kept)
    [message] = notifier.failures
    assert "broken: FAILED at backup: pg_dump failed: oops" in message
    assert "shop: ok" not in message
    assert notifier.heartbeats == 0

def test_run_with_a_failed_check(
    fake_tools: FakeTools,
    fake_server: FakeServer,
    storage: LocalStorage,
    notifier: FakeNotifier,
    tmp_path: Path,
) -> None:
    old = store_backup(storage, created_at="2020-01-01T00:00:00Z")
    fake_server.psql("echo 499")

    result = run(tmp_path, retention={"keep_last": 1})

    assert result.exit_code == ExitCode.VERIFICATION_FAILED
    assert "shop: FAILED at verify: check count: expected '500', got '499'" in result.stderr
    assert storage.exists(old.dump_key)
    assert len(notifier.failures) == 1

def test_run_with_a_failed_prune(
    fake_tools: FakeTools,
    fake_server: FakeServer,
    storage: LocalStorage,
    notifier: FakeNotifier,
    tmp_path: Path,
) -> None:
    storage.put_stream("shop/20200101T000000Z.dump.manifest.json", BytesIO(b"{}"))

    result = run(tmp_path)

    assert result.exit_code == ExitCode.BACKUP_FAILED
    assert "shop: FAILED at prune: " in result.stderr

def test_run_without_verification(
    fake_tools: FakeTools, storage: LocalStorage, notifier: FakeNotifier, tmp_path: Path
) -> None:
    result = run(tmp_path, verify={"enabled": False})

    assert result.exit_code == ExitCode.OK
    assert "shop: ok, 5 B, not verified, " in result.stdout

@pytest.mark.parametrize("dump", ["echo data", "exit 1"])
def test_failed_notification_changes_nothing(
    fake_tools: FakeTools,
    fake_server: FakeServer,
    storage: LocalStorage,
    notifier: FakeNotifier,
    tmp_path: Path,
    dump: str,
) -> None:
    fake_tools.dump(dump)
    notifier.problem = "HTTP 500"

    result = run(tmp_path)

    assert result.exit_code == (ExitCode.OK if dump == "echo data" else ExitCode.BACKUP_FAILED)
    assert "warning: could not send the " in result.stderr
    assert "HTTP 500" in result.stderr
    assert "token123" not in result.output

def test_missing_secret_is_notified(
    storage: LocalStorage,
    notifier: FakeNotifier,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("SHOP_DB_PASSWORD", raising=False)

    result = run(tmp_path)

    assert result.exit_code == ExitCode.CONFIG_ERROR
    [message] = notifier.failures
    assert "not started: Secret 'SHOP_DB_PASSWORD' is not set" in message
    assert list(storage.list()) == []

def test_bug_in_one_database_does_not_stop_the_run(
    fake_tools: FakeTools,
    storage: LocalStorage,
    notifier: FakeNotifier,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    text = "hunter2"

    def buggy_backup(*args: Any) -> None:
        raise KeyError(text)

    monkeypatch.setattr("pgsafe.runner.backup_database", buggy_backup)

    result = run(tmp_path, "blog", "shop")

    assert result.exit_code == ExitCode.BACKUP_FAILED
    assert "shop: FAILED at backup: unexpected KeyError" in result.stderr
    assert "hunter2" not in result.output
    assert len(notifier.failures) == 1

def test_webhook_must_be_discord(
    storage: LocalStorage,
    notifier: FakeNotifier,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("WEBHOOK_URL", "https://hooks.example.com/token123")

    result = run(tmp_path)

    assert result.exit_code == ExitCode.CONFIG_ERROR
    assert "WEBHOOK_URL must be a Discord webhook" in result.stderr
    assert "token123" not in result.output
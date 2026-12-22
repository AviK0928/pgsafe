import os
from pathlib import Path
from typing import Any

import pytest
import yaml
from pyrage.x25519 import Identity
from typer.testing import CliRunner

from pgsafe.cli import ExitCode, _format_size, app
from pgsafe.storage.local import LocalStorage
from test_dumper import FakeTools
from test_verifier import FakeServer, fake_server, flip_byte, recorded, store_backup

__all__ = ["fake_server"]  # a fixture, so pytest needs it here

COMMANDS = ["backup", "verify", "run", "list", "restore", "prune"]
STUBS = ["run", "prune"]

runner = CliRunner()

@pytest.fixture
def fake_tools(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> FakeTools:
    folder = tmp_path / "bin"
    folder.mkdir()
    monkeypatch.setenv("PATH", f"{folder}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("SHOP_DB_PASSWORD", "hunter2")
    return FakeTools(folder)

def write_config(tmp_path: Path, databases: tuple[str, ...] = ("shop",), **extra: Any) -> str:
    """Write a config that stores backups in tmp_path/backups, and return its path."""
    config = {
        "databases": [
            {
                "name": name,
                "host": "db",
                "dbname": name,
                "user": "shop",
                "password_env": "SHOP_DB_PASSWORD",
            }
            for name in databases
        ],
        "storage": {"local": {"path": str(tmp_path / "backups")}},
        "verify": {"enabled": False},
        "retention": {"keep_last": 3},
    }
    file = tmp_path / "pgsafe.yaml"
    file.write_text(yaml.safe_dump(config | extra), encoding="utf-8")
    return str(file)

def stored_files(tmp_path: Path) -> list[str]:
    return sorted(path.name for path in (tmp_path / "backups").rglob("*") if path.is_file())

def test_help_lists_every_command() -> None:
    result = runner.invoke(app, ["--help"])

    assert result.exit_code == ExitCode.OK
    for command in COMMANDS:
        assert command in result.output

def test_every_command_has_a_description() -> None:
    missing = [
        command.callback.__name__
        for command in app.registered_commands
        if command.callback and not command.help
    ]
    assert missing == []

@pytest.mark.parametrize("command", STUBS)
def test_stub_never_reports_success(command: str, tmp_path: Path) -> None:
    result = runner.invoke(app, [command, "--config", write_config(tmp_path)])

    assert result.exit_code == ExitCode.BACKUP_FAILED
    assert "not implemented" in result.output

@pytest.mark.parametrize("command", COMMANDS)
def test_missing_config_is_a_config_error(command: str, tmp_path: Path) -> None:
    result = runner.invoke(app, [command, "--config", str(tmp_path / "missing.yaml")])

    assert result.exit_code == ExitCode.CONFIG_ERROR

@pytest.mark.parametrize(
    "arguments", [["bakup"], ["--bogus"], ["backup"], ["backup", "--bogus"], ["backup", "-c"]]
)
def test_mistyped_command_is_a_config_error(arguments: list[str]) -> None:
    assert runner.invoke(app, arguments).exit_code == ExitCode.CONFIG_ERROR

@pytest.mark.parametrize("command", ["backup", "list"])
def test_invalid_config(command: str, tmp_path: Path) -> None:
    config = write_config(tmp_path, retention={"keep_last": 0})

    result = runner.invoke(app, [command, "--config", config])

    assert result.exit_code == ExitCode.CONFIG_ERROR
    assert "retention.keep_last" in result.output

def test_backup_then_list(fake_tools: FakeTools, tmp_path: Path) -> None:
    config = write_config(tmp_path)

    result = runner.invoke(app, ["backup", "--config", config])
    listing = runner.invoke(app, ["list", "--config", config])

    assert result.exit_code == ExitCode.OK
    assert result.output.startswith("shop: ok, 5 B in ")
    assert listing.exit_code == ExitCode.OK
    header, row = listing.output.splitlines()
    assert header.split() == [
        "DATABASE",
        "CREATED",
        "(UTC)",
        "SIZE",
        "ENCRYPTED",
        "VERIFIED",
        "FILE",
    ]
    assert row.startswith("shop ")
    assert " 5 B " in row
    assert " no " in row
    assert " pending " in row
    assert row.endswith(".dump")

def test_list_without_backups(tmp_path: Path) -> None:
    result = runner.invoke(app, ["list", "--config", write_config(tmp_path)])

    assert result.exit_code == ExitCode.OK
    assert result.output == "No backups found.\n"

def test_list_with_damaged_manifest(tmp_path: Path) -> None:
    folder = tmp_path / "backups" / "shop"
    folder.mkdir(parents=True)
    (folder / "20261222T083000Z.dump.manifest.json").write_text("{}", encoding="utf-8")

    result = runner.invoke(app, ["list", "--config", write_config(tmp_path)])

    assert result.exit_code == ExitCode.BACKUP_FAILED
    assert "is damaged" in result.output

def test_one_failed_database_does_not_stop_the_others(
    fake_tools: FakeTools, tmp_path: Path
) -> None:
    fake_tools.dump('if [ "$PGDATABASE" = broken ]; then echo oops >&2; exit 1; fi; echo data')

    config = write_config(tmp_path, databases=("broken", "shop"))
    result = runner.invoke(app, ["backup", "--config", config])

    assert result.exit_code == ExitCode.BACKUP_FAILED
    assert "broken: FAILED: pg_dump failed: oops" in result.stderr
    assert "1 of 2 backups failed" in result.stderr
    assert "shop: ok" in result.stdout
    assert len(stored_files(tmp_path)) == 2  # shop's dump and manifest

def test_missing_password_stops_before_any_backup(
    fake_tools: FakeTools, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("SHOP_DB_PASSWORD")

    result = runner.invoke(app, ["backup", "--config", write_config(tmp_path)])

    assert result.exit_code == ExitCode.CONFIG_ERROR
    assert "SHOP_DB_PASSWORD" in result.output
    assert stored_files(tmp_path) == []

def test_encrypted_backup(
    fake_tools: FakeTools, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AGE_RECIPIENT", str(Identity.generate().to_public()))
    config = write_config(tmp_path, encryption={"enabled": True, "recipient_env": "AGE_RECIPIENT"})

    result = runner.invoke(app, ["backup", "--config", config])

    assert result.exit_code == ExitCode.OK
    assert stored_files(tmp_path)[0].endswith(".dump.age")

def test_bad_encryption_key_never_falls_back_to_plain(
    fake_tools: FakeTools, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AGE_RECIPIENT", "not-a-key")
    config = write_config(tmp_path, encryption={"enabled": True, "recipient_env": "AGE_RECIPIENT"})

    result = runner.invoke(app, ["backup", "--config", config])

    assert result.exit_code == ExitCode.CONFIG_ERROR
    assert stored_files(tmp_path) == []

@pytest.mark.parametrize(
    ("size", "expected"),
    [
        (0, "0 B"),
        (1023, "1023 B"),
        (1536, "1.5 KiB"),
        (5 * 1024**3, "5.0 GiB"),
        (1024**4, "1.0 TiB"),
    ],
)
def test_format_size(size: int, expected: str) -> None:
    assert _format_size(size) == expected

VERIFY = {"verify": {"enabled": True, "url_env": "VERIFY_URL"}}
CHECK = {"name": "count", "sql": "SELECT count(*) FROM orders", "expect": "equals", "value": 500}

@pytest.fixture
def storage(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> LocalStorage:
    """The storage from write_config, with the URLs for verify and restore set."""
    monkeypatch.setenv("VERIFY_URL", "postgresql://postgres:hunter2@throwaway/postgres")
    monkeypatch.setenv("TARGET_URL", "postgresql://ann:hunter2@prod:5433/shop_new")
    return LocalStorage(tmp_path / "backups")

def write_verify_config(tmp_path: Path, databases: tuple[str, ...] = ("shop",)) -> str:
    """Like write_config, but with a verify server and a check for every database."""
    file = Path(write_config(tmp_path, databases, **VERIFY))
    config = yaml.safe_load(file.read_text(encoding="utf-8"))
    for database in config["databases"]:
        database["checks"] = [CHECK]
    file.write_text(yaml.safe_dump(config), encoding="utf-8")
    return str(file)

def test_verify_then_list(
    fake_server: FakeServer, storage: LocalStorage, tmp_path: Path
) -> None:
    store_backup(storage)
    config = write_verify_config(tmp_path)

    result = runner.invoke(app, ["verify", "--config", config])
    listing = runner.invoke(app, ["list", "--config", config])

    assert result.exit_code == ExitCode.OK
    assert result.output.startswith("shop: verified in ")
    assert "checks passed: 1, shop/20261222T083000Z.dump" in result.output
    assert " passed " in listing.output

def test_verify_picks_the_newest_or_the_given_backup(
    fake_server: FakeServer, storage: LocalStorage, tmp_path: Path
) -> None:
    old = store_backup(storage, created_at="2026-12-20T08:30:00Z")
    new = store_backup(storage, created_at="2026-12-21T08:30:00Z")
    config = write_verify_config(tmp_path)

    assert runner.invoke(app, ["verify", "-c", config]).exit_code == ExitCode.OK
    assert recorded(storage, new).status == "passed"
    assert recorded(storage, old).status == "pending"

    result = runner.invoke(app, ["verify", "-c", config, "--key", old.dump_key])
    assert result.exit_code == ExitCode.OK
    assert recorded(storage, old).status == "passed"

def test_one_bad_backup_does_not_stop_the_others(
    fake_server: FakeServer, storage: LocalStorage, tmp_path: Path
) -> None:
    flip_byte(storage, store_backup(storage, db="broken"))
    store_backup(storage)

    config = write_verify_config(tmp_path, databases=("broken", "missing", "shop"))
    result = runner.invoke(app, ["verify", "--config", config])

    assert result.exit_code == ExitCode.VERIFICATION_FAILED
    assert "broken: FAILED: the dump is corrupt" in result.stderr
    assert "missing: could not verify: no finished backup of missing" in result.stderr
    assert "2 of 3 verifications failed" in result.stderr
    assert "shop: verified" in result.stdout

def test_failed_check_exits_with_2(
    fake_server: FakeServer, storage: LocalStorage, tmp_path: Path
) -> None:
    store_backup(storage)
    fake_server.psql("echo 499")

    result = runner.invoke(app, ["verify", "--config", write_verify_config(tmp_path)])

    assert result.exit_code == ExitCode.VERIFICATION_FAILED
    assert "check count: expected '500', got '499'" in result.stderr

def test_verify_needs_a_server(storage: LocalStorage, tmp_path: Path) -> None:
    result = runner.invoke(app, ["verify", "--config", write_config(tmp_path)])

    assert result.exit_code == ExitCode.CONFIG_ERROR
    assert "verify.url_env" in result.output

@pytest.mark.parametrize("key", ["other/20261222T083000Z.dump", "../secret"])
def test_verify_rejects_a_strange_key(storage: LocalStorage, tmp_path: Path, key: str) -> None:
    config = write_verify_config(tmp_path)

    result = runner.invoke(app, ["verify", "--config", config, "--key", key])

    assert result.exit_code == ExitCode.CONFIG_ERROR

def restore(tmp_path: Path, *arguments: str, target: str = "TARGET_URL") -> Any:
    config = write_config(tmp_path)
    return runner.invoke(
        app, ["restore", "--config", config, "--target-env", target, *arguments]
    )

def test_restore_without_yes_changes_nothing(
    fake_server: FakeServer, storage: LocalStorage, tmp_path: Path
) -> None:
    store_backup(storage)

    result = restore(tmp_path)

    assert result.exit_code == ExitCode.CONFIG_ERROR
    assert "Backup: shop/20261222T083000Z.dump (verification: pending)" in result.stdout
    assert "Target: postgresql://ann:***@prod:5433/shop_new" in result.stdout
    assert "Nothing was changed. Add --yes" in result.stderr
    assert "hunter2" not in result.output
    assert fake_server.calls == ""

def test_restore_with_yes(fake_server: FakeServer, storage: LocalStorage, tmp_path: Path) -> None:
    store_backup(storage)

    result = restore(tmp_path, "--yes")

    assert result.exit_code == ExitCode.OK
    assert result.output.index("Target: ") < result.output.index("Restored.")
    assert "hunter2" not in result.output
    assert fake_server.restored

def test_restore_refuses_a_target_with_tables(
    fake_server: FakeServer, storage: LocalStorage, tmp_path: Path
) -> None:
    store_backup(storage)
    fake_server.psql("", relations="echo 3")

    result = restore(tmp_path, "--yes")

    assert result.exit_code == ExitCode.BACKUP_FAILED
    assert "is not empty" in result.stderr
    assert "hunter2" not in result.output
    assert not fake_server.restored

def test_restore_of_a_corrupt_backup(
    fake_server: FakeServer, storage: LocalStorage, tmp_path: Path
) -> None:
    flip_byte(storage, store_backup(storage))

    result = restore(tmp_path, "--yes")

    assert result.exit_code == ExitCode.VERIFICATION_FAILED
    assert "Nothing was restored" in result.stderr
    assert not fake_server.restored

def test_target_url_on_the_command_line_is_not_repeated(
    storage: LocalStorage, tmp_path: Path
) -> None:
    result = restore(tmp_path, "--yes", target="postgresql://ann:hunter2@prod/shop")

    assert result.exit_code == ExitCode.CONFIG_ERROR
    assert "hunter2" not in result.output

def test_restore_asks_which_database(storage: LocalStorage, tmp_path: Path) -> None:
    config = write_config(tmp_path, databases=("shop", "blog"))

    result = runner.invoke(app, ["restore", "-c", config, "--target-env", "TARGET_URL"])

    assert result.exit_code == ExitCode.CONFIG_ERROR
    assert "add --db or --key" in result.output
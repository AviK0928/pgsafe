from pathlib import Path

import pytest
from typer.testing import CliRunner

from pgsafe.cli import ExitCode, app

COMMANDS = ["backup", "verify", "run", "list", "restore", "prune"]

runner = CliRunner()

def test_help_lists_every_command():
    result = runner.invoke(app, ["--help"])
    assert result.exit_code == ExitCode.OK
    for command in COMMANDS:
        assert command in result.output

@pytest.mark.parametrize("command", COMMANDS)
def test_stub_never_reports_success(command: str, tmp_path: Path) -> None:
    config = tmp_path / "pgsafe.yaml"
    config.touch()

    result = runner.invoke(app, [command, "--config", str(config)])

    assert result.exit_code == ExitCode.BACKUP_FAILED
    assert "not implemented" in result.output

@pytest.mark.parametrize("command", COMMANDS)
def test_missing_config_is_a_config_error(command: str, tmp_path: Path) -> None:
    result = runner.invoke(app, [command, "--config", str(tmp_path / "pgsafe.yaml")])

    assert result.exit_code == ExitCode.CONFIG_ERROR

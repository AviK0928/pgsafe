from pathlib import Path

import pytest

from pgsafe.cli import ExitCode, app
from pgsafe.config import load_config
from test_cli import runner, write_config

VM = Path(__file__).parent.parent / "deploy" / "vm"

def test_config_for_the_vm_is_valid() -> None:
    config = load_config(VM / "pgsafe.yaml")

    env_example = (VM / ".env.example").read_text(encoding="utf-8")
    assert config.verify.enabled
    assert config.encryption.enabled
    for name in (
        config.databases[0].password_env,
        config.encryption.recipient_env,
        config.encryption.identity_env,
        config.notify.webhook_url_env,
        config.notify.heartbeat_url_env,
    ):
        assert f"\n{name}=" in env_example

def test_config_path_from_the_environment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PGSAFE_CONFIG", write_config(tmp_path))

    result = runner.invoke(app, ["list"])

    assert result.exit_code == ExitCode.OK
    assert "No backups found." in result.output
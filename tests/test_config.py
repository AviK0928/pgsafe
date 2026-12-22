import copy
from pathlib import Path
from typing import Any

import pytest
import yaml
from pydantic import ValidationError

from pgsafe.config import Config, ConfigError, load_config, resolve_secret

EXAMPLES = Path(__file__).parent.parent / "examples"

VALID: dict[str, Any] = {
    "databases": [
        {
            "name": "shop",
            "host": "localhost",
            "dbname": "shop",
            "user": "shop",
            "password_env": "SHOP_DB_PASSWORD",
            "checks": [{"name": "has-orders", "sql": "SELECT 1", "expect": "non_empty"}],
        }
    ],
    "storage": {
        "r2": {
            "endpoint_url": "https://abc.r2.cloudflarestorage.com",
            "bucket": "backups",
            "prefix": "prod",
            "access_key_env": "R2_ACCESS_KEY_ID",
            "secret_key_env": "R2_SECRET_ACCESS_KEY",
        }
    },
    "verify": {"enabled": True, "url_env": "VERIFY_DATABASE_URL"},
    "retention": {"keep_last": 3},
}

DATABASE = ("databases", 0)
CHECK = ("databases", 0, "checks", 0)
R2 = ("storage", "r2")


"""Return a copy of VALID with the value at `path` replaced."""
def changed(path: tuple[str | int, ...], value: Any) -> dict[str, Any]:
    data = copy.deepcopy(VALID)
    target: Any = data
    for part in path[:-1]:
        target = target[part]
    target[path[-1]] = value
    return data


def load(tmp_path: Path, data: Any) -> Config:
    file = tmp_path / "pgsafe.yaml"
    file.write_text(yaml.safe_dump(data), encoding="utf-8")
    return load_config(file)


@pytest.mark.parametrize("name", ["pgsafe.dev.yaml", "pgsafe.r2.yaml"])
def test_examples_are_valid(name: str) -> None:
    load_config(EXAMPLES / name)


def test_defaults(tmp_path: Path) -> None:
    config = load(tmp_path, VALID)

    assert config.databases[0].port == 5432
    assert config.retention.keep_daily == 0
    assert config.encryption.enabled is False
    assert config.notify.webhook_url_env is None


def test_config_is_read_only(tmp_path: Path) -> None:
    config = load(tmp_path, VALID)

    with pytest.raises(ValidationError):
        config.retention.keep_last = 99


@pytest.mark.parametrize(
    ("path", "value", "expected"),
    [
        (("retention", "keep_dayly"), 7, "retention.keep_dayly: Extra inputs"),
        (("retention", "keep_last"), 0, "retention.keep_last"),
        (("databases",), [], "must have at least one database"),
        (("databases",), VALID["databases"] * 2, "Duplicate shop"),
        ((*DATABASE, "name"), "../etc", "databases.0.name"),
        ((*DATABASE, "port"), 70000, "databases.0.port"),
        ((*DATABASE, "checks"), VALID["databases"][0]["checks"] * 2, "Duplicate has-orders"),
        ((*CHECK, "expect"), "equals", "equals need a value"),
        ((*CHECK, "value"), 5, "only makes sense with"),
        (("storage",), {}, "Set either R2 or local"),
        (("storage", "local"), {"path": "backups"}, "Set either R2 or local"),
        ((*R2, "endpoint_url"), "http://abc.example.com", "https://"),
        ((*R2, "endpoint_url"), "https://abc.example.com/backups", "must not have a path"),
        ((*R2, "prefix"), "a/../b", "storage.r2.prefix"),
        (("verify",), {"enabled": True}, "url_env required for verification"),
        (("encryption",), {"enabled": True}, "recipient_env required for encryption"),
        (
            ("encryption",),
            {"enabled": True, "recipient_env": "AGE_RECIPIENT"},
            "identity_env is required for verification",
        ),
    ],
)
def test_invalid_config_is_rejected(
    tmp_path: Path, path: tuple[str | int, ...], value: Any, expected: str
) -> None:
    with pytest.raises(ConfigError) as caught:
        load(tmp_path, changed(path, value))

    assert expected in str(caught.value)


@pytest.mark.parametrize("section", ["databases", "storage", "verify", "retention"])
def test_required_sections(tmp_path: Path, section: str) -> None:
    data = {key: value for key, value in VALID.items() if key != section}

    with pytest.raises(ConfigError, match=f"{section}: Field required"):
        load(tmp_path, data)


def test_every_problem_is_reported_at_once(tmp_path: Path) -> None:
    data = changed(("retention", "keep_last"), 0)
    data["databases"][0]["port"] = 0

    with pytest.raises(ConfigError) as caught:
        load(tmp_path, data)

    assert "retention.keep_last" in str(caught.value)
    assert "databases.0.port" in str(caught.value)


def test_secret_pasted_into_yaml_is_not_echoed(tmp_path: Path) -> None:
    with pytest.raises(ConfigError) as caught:
        load(tmp_path, changed((*DATABASE, "password_env"), "hunter2"))

    assert "NAME of an Env_variable" in str(caught.value)
    assert "hunter2" not in str(caught.value)


def test_broken_yaml_reports_position_without_contents(tmp_path: Path) -> None:
    file = tmp_path / "pgsafe.yaml"
    file.write_text("storage:\n  password: hunter2: oops\n", encoding="utf-8")

    with pytest.raises(ConfigError, match="not valid YAML near line 2") as caught:
        load_config(file)

    assert "hunter2" not in str(caught.value)


@pytest.mark.parametrize("contents", ["", "just text", "- a\n- b"])
def test_yaml_that_is_not_a_mapping(tmp_path: Path, contents: str) -> None:
    file = tmp_path / "pgsafe.yaml"
    file.write_text(contents, encoding="utf-8")

    with pytest.raises(ConfigError):
        load_config(file)


def test_missing_file(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="Cannot read"):
        load_config(tmp_path / "missing.yaml")


def test_resolve_secret_is_masked_when_printed() -> None:
    secret = resolve_secret("DB_PASSWORD", {"DB_PASSWORD": "hunter2"})

    assert secret.get_secret_value() == "hunter2"
    assert "hunter2" not in f"{secret} {secret!r}"


@pytest.mark.parametrize("env", [{}, {"DB_PASSWORD": ""}, {"DB_PASSWORD": "  "}])
def test_missing_or_empty_secret(env: dict[str, str]) -> None:
    with pytest.raises(ConfigError, match="DB_PASSWORD"):
        resolve_secret("DB_PASSWORD", env)
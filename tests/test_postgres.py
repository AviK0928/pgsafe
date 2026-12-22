import pytest
from pydantic import SecretStr

from pgsafe.config import ConfigError
from pgsafe.postgres import Server, parse_server_url


def parse(url: str) -> Server:
    return parse_server_url("VERIFY_URL", SecretStr(url))

def test_parse_full_url() -> None:
    server = parse("postgresql://ann:p%40ss%2Fword@db.example.com:5433/shop?sslmode=require")

    env = server.env()
    assert env["PGHOST"] == "db.example.com"
    assert env["PGPORT"] == "5433"
    assert env["PGUSER"] == "ann"
    assert env["PGPASSWORD"] == "p@ss/word"
    assert env["PGDATABASE"] == "shop"
    assert env["PGSSLMODE"] == "require"

def test_defaults_and_no_leaked_password(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PGPASSWORD", "for-another-server")

    env = parse("postgres://ann@localhost").env()

    assert env["PGPORT"] == "5432"
    assert env["PGDATABASE"] == "postgres"
    assert "PGPASSWORD" not in env

@pytest.mark.parametrize(
    ("url", "shown"),
    [
        ("postgresql://ann:hunter2@db/shop", "postgresql://ann:***@db:5432/shop"),
        ("postgresql://ann@[::1]:5433/shop", "postgresql://ann@[::1]:5433/shop"),
    ],
)
def test_printing_a_server_hides_the_password(url: str, shown: str) -> None:
    assert str(parse(url)) == shown
    assert "hunter2" not in repr(parse(url))

@pytest.mark.parametrize(
    "url",
    [
        "hunter2",
        "mysql://ann:hunter2@db/shop",
        "postgresql://:hunter2@db/shop",
        "postgresql://ann:hunter2@/shop",
        "postgresql://ann:hunter2#x@db/shop",  # an unescaped # cuts the URL short
        "postgresql://ann:x@db:hunter2/shop",
        "postgresql://ann:x@db/shop?password=hunter2",
    ],
)
def test_bad_url_is_never_repeated(url: str) -> None:
    with pytest.raises(ConfigError, match="VERIFY_URL") as caught:
        parse(url)

    assert "hunter2" not in str(caught.value)
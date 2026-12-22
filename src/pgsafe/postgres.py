import os
import re
import subprocess
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import IO
from urllib.parse import parse_qsl, unquote, urlsplit

from pydantic import SecretStr

from pgsafe.config import ConfigError, DatabaseConfig

_URL_OPTIONS = {"sslmode": "PGSSLMODE", "sslrootcert": "PGSSLROOTCERT"}

_CONNECTION_LOST = 2

"""A Postgres tool could not do its job. The message is safe to print."""
class PostgresError(Exception):
    def __init__(self, message: str, exit_code: int | None = None) -> None:
        super().__init__(message)
        self.connection_lost = exit_code == _CONNECTION_LOST

@dataclass(frozen=True)
class Server:
    host: str
    port: int
    user: str
    password: SecretStr | None
    dbname: str
    options: Mapping[str, str] = field(default_factory=dict)

    def __str__(self) -> str:
        password = ":***" if self.password else ""
        host = f"[{self.host}]" if ":" in self.host else self.host
        return f"postgresql://{self.user}{password}@{host}:{self.port}/{self.dbname}"

    def env(self, dbname: str | None = None) -> dict[str, str]:
        env = {
            "PGCONNECT_TIMEOUT": "10",
            **os.environ,
            **self.options,
            "PGHOST": self.host,
            "PGPORT": str(self.port),
            "PGDATABASE": dbname or self.dbname,
            "PGUSER": self.user,
        }
        env.pop("PGPASSWORD", None)
        if self.password:
            env["PGPASSWORD"] = self.password.get_secret_value()
        return env

def server_from_config(database: DatabaseConfig, password: SecretStr) -> Server:
    return Server(database.host, database.port, database.user, password, database.dbname)

def parse_server_url(name: str, value: SecretStr) -> Server:
    try:
        url = urlsplit(value.get_secret_value().strip())
        host, port = url.hostname, url.port or 5432
        options = dict(parse_qsl(url.query, keep_blank_values=True))
    except ValueError:
        host, port, options = None, 0, {}
    if host is None or url.scheme not in {"postgresql", "postgres"} or not url.username:
        raise ConfigError(
            f"{name} must look like postgresql://user:password@host:5432/dbname, with "
            "special characters in the password percent-encoded (@ is %40, / is %2F, # is %23)"
        )
    if not options.keys() <= _URL_OPTIONS.keys():
        raise ConfigError(f"{name} may only have these parameters: {', '.join(_URL_OPTIONS)}")
    return Server(
        host=unquote(host),
        port=port,
        user=unquote(url.username),
        password=SecretStr(unquote(url.password)) if url.password else None,
        dbname=unquote(url.path.removeprefix("/")) or "postgres",
        options={_URL_OPTIONS[key]: option for key, option in options.items()},
    )

"""Run SQL and return the bare result: one line per row, without headers."""
def query(env: dict[str, str], sql: str) -> str:
    options = ["--no-psqlrc", "--no-password", "--quiet", "--tuples-only", "--no-align"]
    return run_tool(["psql", *options, f"--command={sql}"], env)

"""Ask the server for its version, such as `17.2`."""
def server_version(env: dict[str, str]) -> str:
    # Debian's packages say "17.2 (Debian 17.2-1.pgdg120+1)".
    return query(env, "SHOW server_version").split()[0]

"""The version of an installed tool. It prints `pg_dump (PostgreSQL) 18.6`."""
def client_version(tool: str, env: dict[str, str]) -> str:
    return run_tool([tool, "--version"], env).split()[2]

def major(version_text: str) -> int:
    match = re.match(r"\d+", version_text)
    if match is None:
        raise PostgresError(f"cannot understand Postgres version {version_text!r}")
    return int(match.group())

"""Run a short command and return its output."""
def run_tool(command: list[str], env: dict[str, str], stdin: IO[bytes] | None = None) -> str:
    try:
        result = subprocess.run(  # noqa: S603 - fixed commands, and no shell
            command,
            env=env,
            stdin=stdin or subprocess.DEVNULL,
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )
    except FileNotFoundError:
        raise PostgresError(f"{command[0]} is not installed or not on PATH") from None
    if result.returncode != 0:
        raise PostgresError(f"{command[0]} failed: {result.stderr.strip()}", result.returncode)
    return result.stdout
import os
import subprocess
from collections.abc import Iterator
from dataclasses import dataclass

import pytest
from pydantic import SecretStr
from testcontainers.community.postgres import PostgresContainer

from pgsafe.config import DatabaseConfig

SEED = """
CREATE TABLE orders (id bigint PRIMARY KEY, status text NOT NULL);
INSERT INTO orders SELECT n, 'paid' FROM generate_series(1, 500) AS n;
"""


@dataclass(frozen=True)
class LiveDatabase:
    """A running Postgres with 500 orders in it."""

    config: DatabaseConfig
    password: SecretStr


@pytest.fixture(scope="session")
def live_database() -> Iterator[LiveDatabase]:
    """Start Postgres in Docker once, and share it between all tests that need it."""
    with PostgresContainer(
        "postgres:17", username="shop", password="shop_test", dbname="shop", driver=None
    ) as container:
        config = DatabaseConfig(
            name="shop",
            host=container.get_container_host_ip(),
            port=int(container.get_exposed_port(5432)),
            dbname="shop",
            user="shop",
            password_env="SHOP_DB_PASSWORD",
        )
        subprocess.run(
            ["psql", "--no-psqlrc", "--quiet", "--set=ON_ERROR_STOP=1"],
            input=SEED,
            text=True,
            check=True,
            env={
                **os.environ,
                "PGHOST": config.host,
                "PGPORT": str(config.port),
                "PGDATABASE": config.dbname,
                "PGUSER": config.user,
                "PGPASSWORD": "shop_test",
            },
        )
        yield LiveDatabase(config, SecretStr("shop_test"))
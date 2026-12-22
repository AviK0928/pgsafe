"""Storage backend for backups"""
import os
from collections.abc import Mapping

from pgsafe.config import ConfigError, StoreConfig, resolve_secret
from pgsafe.storage.base import Storage
from pgsafe.storage.local import LocalStorage
from pgsafe.storage.r2 import S3Storage, create_s3_client

"""Build the storage backend that the config asks for."""
def create_storage(config: StoreConfig, env: Mapping[str, str] = os.environ) -> Storage:
    if config.local is not None:
        return LocalStorage(config.local.path)
    if config.r2 is not None:
        client = create_s3_client(
            config.r2.endpoint_url,
            resolve_secret(config.r2.access_key_env, env),
            resolve_secret(config.r2.secret_key_env, env),
        )
        return S3Storage(client, config.r2.bucket, config.r2.prefix)
    raise ConfigError("no storage configured")
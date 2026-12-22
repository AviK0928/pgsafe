import sys
import traceback
from dataclasses import dataclass
from typing import Literal

from pydantic import SecretStr
from pyrage.x25519 import Identity, Recipient

from pgsafe.config import ConfigError, DatabaseConfig, RetentionConfig
from pgsafe.dumper import BackupError, backup_database
from pgsafe.encryption import EncryptionError
from pgsafe.manifest import Manifest, ManifestError
from pgsafe.postgres import PostgresError, Server
from pgsafe.pruner import PruneResult, prune_database
from pgsafe.storage.base import Storage, StorageError
from pgsafe.verifier import BadBackupError, verify_backup

type Step = Literal["backup", "verify", "prune"]

_EXPECTED = (
    BackupError,
    BadBackupError,
    ConfigError,
    EncryptionError,
    ManifestError,
    PostgresError,
    StorageError,
    OSError,
)

"""How far one database got. `failed_step` and `error` are None if all went well."""
@dataclass(frozen=True)
class RunResult:
    db: str
    manifest: Manifest | None = None
    pruned: PruneResult | None = None
    failed_step: Step | None = None
    error: str | None = None

"""Back up one database, verify that backup, then prune old ones.
    A failed step skips the rest, so old backups are only deleted after a good new one.
    Without a server, verification is skipped. This never raises an ordinary error.
    """
def run_database(
    database: DatabaseConfig,
    password: SecretStr,
    storage: Storage,
    retention: RetentionConfig,
    recipient: Recipient | None = None,
    server: Server | None = None,
    identity: Identity | None = None,
) -> RunResult:
    step: Step = "backup"
    manifest: Manifest | None = None
    try:
        manifest = backup_database(database, password, storage, recipient)
        if server is not None:
            step = "verify"
            manifest = verify_backup(manifest, database.checks, server, storage, identity)
        step = "prune"
        pruned = prune_database(storage, database.name, retention)
    except _EXPECTED as error:
        message = str(error) or type(error).__name__
        return RunResult(database.name, manifest, failed_step=step, error=message)
    except Exception as error:
        # A bug must not stop the other databases or the notification. Print where it
        # happened, but not the message, because nobody checked that it is safe to show.
        traceback.print_tb(error.__traceback__, file=sys.stderr)
        message = f"unexpected {type(error).__name__}"
        return RunResult(database.name, manifest, failed_step=step, error=message)
    return RunResult(database.name, manifest, pruned)
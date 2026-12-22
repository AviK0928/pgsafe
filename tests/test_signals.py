import os
import signal
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

from pgsafe.cli import ExitCode
from pgsafe.signals import Terminated, raise_on_sigterm
from pgsafe.storage.local import LocalStorage
from pgsafe.storage.r2 import S3Storage
from test_cli import fake_tools, storage
from test_cli_run import FakeNotifier, notifier, run
from test_dumper import FakeTools
from test_storage import BUCKET, KEY, PipeLikeReader, s3_client
from test_verifier import FakeServer, fake_server, store_backup

if TYPE_CHECKING:
    from mypy_boto3_s3 import S3Client

__all__ = ["fake_server", "fake_tools", "notifier", "s3_client", "storage"]  # fixtures

# A fake tool's parent process is pytest, so this sends us a real SIGTERM.
STOP_PGSAFE = "kill -TERM $PPID; exec sleep 30"

def test_cleanup_survives_a_second_sigterm() -> None:
    before = signal.getsignal(signal.SIGTERM)
    cleaned_up = False

    with pytest.raises(Terminated) as stopped, raise_on_sigterm():
        try:
            os.kill(os.getpid(), signal.SIGTERM)
        finally:
            os.kill(os.getpid(), signal.SIGTERM)
            cleaned_up = True

    assert cleaned_up
    assert stopped.value.code == ExitCode.TERMINATED
    assert signal.getsignal(signal.SIGTERM) == before

def test_stop_during_the_dump(
    fake_tools: FakeTools,
    fake_server: FakeServer,
    storage: LocalStorage,
    notifier: FakeNotifier,
    tmp_path: Path,
) -> None:
    fake_tools.dump(f"echo half a dump; {STOP_PGSAFE}")
    old = store_backup(storage)

    result = run(tmp_path, "shop", "blog")

    assert result.exit_code == ExitCode.TERMINATED
    assert list(storage.list()) == [old.dump_key, old.key]
    message = "pgsafe run: stopped by SIGTERM, 0 of 2 databases done"
    assert message in result.stderr
    assert (notifier.heartbeats, notifier.failures) == (0, [message])

def test_stop_during_the_restore(
    fake_tools: FakeTools,
    fake_server: FakeServer,
    storage: LocalStorage,
    notifier: FakeNotifier,
    tmp_path: Path,
) -> None:
    fake_server.pg_restore(STOP_PGSAFE)

    result = run(tmp_path)

    assert result.exit_code == ExitCode.TERMINATED
    assert fake_server.cleaned_up
    assert len(list(storage.list("shop/"))) == 2  # the new backup is finished, so it stays
    assert len(notifier.failures) == 1

def test_stop_reports_earlier_failures(
    fake_tools: FakeTools,
    fake_server: FakeServer,
    storage: LocalStorage,
    notifier: FakeNotifier,
    tmp_path: Path,
) -> None:
    broken = 'if [ "$PGDATABASE" = broken ]; then echo oops >&2; exit 1; fi'
    fake_tools.dump(f"{broken}; {STOP_PGSAFE}")

    run(tmp_path, "broken", "shop")

    [message] = notifier.failures
    assert "stopped by SIGTERM, 1 of 2 databases done" in message
    assert "broken: FAILED at backup: pg_dump failed: oops" in message

def test_stop_during_a_multipart_upload_aborts_it(s3_client: S3Client) -> None:
    class StoppedReader(PipeLikeReader):
        def read(self, size: int = -1, /) -> bytes:
            chunk = super().read(size)
            if self._data.tell() >= 20_000_000:
                os.kill(os.getpid(), signal.SIGTERM)
            return chunk

    with pytest.raises(Terminated), raise_on_sigterm():
        S3Storage(s3_client, BUCKET).put_stream(KEY, StoppedReader(bytes(40_000_000)))

    assert s3_client.list_multipart_uploads(Bucket=BUCKET).get("Uploads", []) == []
    assert not S3Storage(s3_client, BUCKET).exists(KEY)
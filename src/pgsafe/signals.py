import signal
from collections.abc import Iterator
from contextlib import contextmanager
from types import FrameType
from typing import NoReturn


class Terminated(SystemExit):
    def __init__(self) -> None:
        super().__init__(128 + signal.SIGTERM)

@contextmanager
def raise_on_sigterm() -> Iterator[None]:
    def stop(signum: int, frame: FrameType | None) -> NoReturn:
        # A second SIGTERM must not interrupt the cleanup. This is not SIG_IGN, because
        # psql and pg_dump would inherit that.
        signal.signal(signal.SIGTERM, lambda signum, frame: None)
        raise Terminated

    previous = signal.signal(signal.SIGTERM, stop)
    try:
        yield
    finally:
        signal.signal(signal.SIGTERM, previous)
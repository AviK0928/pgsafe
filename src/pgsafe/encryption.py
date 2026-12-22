import os
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from io import BufferedIOBase
from threading import Thread
from typing import cast

import pyrage
from pydantic import SecretStr
from pyrage.x25519 import Identity, Recipient

from pgsafe.config import ConfigError
from pgsafe.storage.base import ByteReader

"""Data could not be encrypted or decrypted. The message is safe to print."""
class EncryptionError(Exception):
    pass

def parse_recipient(value: SecretStr) -> Recipient:
    try:
        return Recipient.from_str(value.get_secret_value().strip())
    except pyrage.RecipientError:
        raise ConfigError("the age recipient is not valid; it should start with 'age1'") from None

def parse_identity(value: SecretStr) -> Identity:
    try:
        return Identity.from_str(value.get_secret_value().strip())
    except pyrage.IdentityError:
        raise ConfigError(
            "the age identity is not valid; it should start with 'AGE-SECRET-KEY-1'"
        ) from None

@contextmanager
def encrypting(source: ByteReader, recipient: Recipient) -> Iterator[ByteReader]:
    def encrypt(reader: BufferedIOBase, writer: BufferedIOBase) -> None:
        pyrage.encrypt_io(reader, writer, [recipient])

    with _transformed(encrypt, source) as reader:
        yield reader

@contextmanager
def decrypting(source: ByteReader, identity: Identity) -> Iterator[ByteReader]:
    def decrypt(reader: BufferedIOBase, writer: BufferedIOBase) -> None:
        pyrage.decrypt_io(reader, writer, [identity])

    with _transformed(decrypt, source) as reader:
        yield reader


type _Transform = Callable[[BufferedIOBase, BufferedIOBase], None]

@contextmanager
def _transformed(transform: _Transform, source: ByteReader) -> Iterator[ByteReader]:
    reader = _TransformedReader(transform, source)
    try:
        yield reader
    finally:
        reader.close()

class _TransformedReader:
    def __init__(self, transform: _Transform, source: ByteReader) -> None:
        read_end, write_end = os.pipe()
        self._transform = transform
        self._source = _ErrorKeeper(source)
        self._output = os.fdopen(read_end, "rb")
        self._error: BaseException | None = None
        self._thread = Thread(target=self._work, args=(os.fdopen(write_end, "wb"),), daemon=True)
        self._thread.start()

    def read(self, size: int = -1, /) -> bytes:
        chunk = self._output.read(size)
        if not chunk and size != 0:
            # The pipe also ends when the thread fails, so find out which it was.
            self._thread.join()
            if self._source.error is not None:
                raise self._source.error
            if self._error is not None:
                raise EncryptionError(f"age failed: {self._error}") from self._error
        return chunk

    def close(self) -> None:
        self._output.close()
        self._thread.join()

    def _work(self, writer: BufferedIOBase) -> None:
        try:
            with writer:
                self._transform(cast("BufferedIOBase", self._source), writer)
        except BaseException as error:  # read() reports it in the main thread
            self._error = error

"""Remembers why reading failed, because pyrage replaces the error with its own."""
class _ErrorKeeper:
    def __init__(self, source: ByteReader) -> None:
        self._source = source
        self.error: BaseException | None = None

    def read(self, size: int = -1, /) -> bytes:
        try:
            return self._source.read(size)
        except BaseException as error:
            self.error = error
            raise
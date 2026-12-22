import re
from collections.abc import Iterator
from contextlib import AbstractContextManager
from typing import Protocol

"""Storage operation failed"""
class StorageError(Exception):
    pass

"""No object with this key"""
class ObjectNotFoundError(StorageError):
    pass

"""Anything read in chunks: file, pipe, network stream"""
class ByteReader(Protocol):
    def read(self,size:int=-1,/) -> bytes:
        ...

"""Flat set of objects, each with a key"""
class Storage(Protocol):
    def put_stream(self,key:str,stream:ByteReader) -> None:
        ...

    def get_stream(self,key:str) -> AbstractContextManager[ByteReader]:
        ...

    def list(self, prefix: str = "") -> Iterator[str]:
        ...

    def delete(self,key:str) -> None:
        ...

    def exists(self, key:str) -> bool:
        ...

_KEY = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*(/[A-Za-z0-9][A-Za-z0-9._-]*)*")

def check_key(key: str) -> str:
    if not _KEY.fullmatch(key):
        raise ValueError(f"Invalid key {key!r}")
    return key
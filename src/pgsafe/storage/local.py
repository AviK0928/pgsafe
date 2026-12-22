import os
import shutil
from collections.abc import Iterator
from contextlib import AbstractContextManager
from pathlib import Path
from tempfile import NamedTemporaryFile

from pgsafe.storage.base import ByteReader, ObjectNotFoundError, check_key

"""Stores each object as a file below `root`"""
class LocalStorage:
    def __init__(self, root: Path) -> None:
        self.root = root

    def put_stream(self, key: str, stream: ByteReader) -> None:
        path_=self._path(key)
        path_.parent.mkdir(parents=True, exist_ok=True)
        with NamedTemporaryFile(dir=path_.parent, prefix=".", suffix=".tmp", delete=False) as file:
            temp = Path(file.name)
            try:
                shutil.copyfileobj(stream, file)
                file.flush()
                os.fsync(file.fileno())
                temp.replace(path_)
            except BaseException:
                temp.unlink(missing_ok=True)
                raise

    def get_stream(self,key:str)->AbstractContextManager[ByteReader]:
        try:
            return self._path(key).open("rb")
        except FileNotFoundError:
            raise ObjectNotFoundError(key) from None

    def list(self, prefix:str="")->Iterator[str]:
        keys=sorted(
            path.relative_to(self.root).as_posix()
            for path in self.root.rglob("*")
            if path.is_file() and not path.name.startswith(".")
        )
        yield from (key for key in keys if key.startswith(prefix))

    def delete(self,key:str)->None:
        self._path(key).unlink(missing_ok=True)

    def exists(self,key:str)->bool:
        return self._path(key).is_file()

    def _path(self,key:str)->Path:
        return self.root / check_key(key)
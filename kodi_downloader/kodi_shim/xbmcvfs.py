"""Kodi `xbmcvfs` module compatibility shim."""

from __future__ import annotations

import os
import shutil
from pathlib import Path

from kodi_downloader.paths import translate_special_path as _translate_special_path
from _bridge import STATE


def translatePath(path: str) -> str:
    data_dir = Path(STATE.data_dir) if STATE.data_dir else None
    return _translate_special_path(
        str(path),
        data_dir=data_dir,
        addon_id=STATE.addon_id or None,
    )


def exists(path: str) -> bool:
    return Path(translatePath(path)).exists()


def mkdir(path: str) -> bool:
    try:
        Path(translatePath(path)).mkdir(exist_ok=True)
        return True
    except OSError:
        return False


def mkdirs(path: str) -> bool:
    try:
        Path(translatePath(path)).mkdir(parents=True, exist_ok=True)
        return True
    except OSError:
        return False


def rmdir(path: str, force: bool = False) -> bool:
    target = Path(translatePath(path))
    try:
        if force:
            shutil.rmtree(target)
        else:
            target.rmdir()
        return True
    except OSError:
        return False


def delete(file: str) -> bool:
    try:
        Path(translatePath(file)).unlink()
        return True
    except OSError:
        return False


def rename(file: str, newFileName: str) -> bool:
    try:
        Path(translatePath(file)).rename(translatePath(newFileName))
        return True
    except OSError:
        return False


def copy(source: str, destination: str) -> bool:
    try:
        src = Path(translatePath(source))
        dst = Path(translatePath(destination))
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dst)
        return True
    except OSError:
        return False


def listdir(path: str) -> tuple[list[str], list[str]]:
    target = Path(translatePath(path))
    dirs: list[str] = []
    files: list[str] = []
    if target.is_dir():
        for entry in target.iterdir():
            if entry.is_dir():
                dirs.append(entry.name)
            else:
                files.append(entry.name)
    return dirs, files


class Stat:
    def __init__(self, path: str) -> None:
        self._stat = Path(translatePath(path)).stat()

    def st_size(self) -> int:
        return int(self._stat.st_size)

    def st_mtime(self) -> int:
        return int(self._stat.st_mtime)

    def st_ctime(self) -> int:
        return int(self._stat.st_ctime)


class File:
    def __init__(self, filepath: str, type: str = "r") -> None:
        resolved = Path(translatePath(filepath))
        if "w" in type:
            resolved.parent.mkdir(parents=True, exist_ok=True)
        self._resolved = resolved
        mode = "wb" if "w" in type else "rb"
        self._fp = open(resolved, mode)

    def read(self, numBytes: int = 0) -> str:
        data = self.readBytes(numBytes)
        return data.decode("utf-8", errors="replace")

    def readBytes(self, numBytes: int = 0) -> bytes:
        if numBytes and numBytes > 0:
            return self._fp.read(numBytes)
        return self._fp.read()

    def write(self, buffer: str | bytes) -> bool:
        if isinstance(buffer, str):
            data = buffer.encode("utf-8")
        else:
            data = buffer
        self._fp.write(data)
        return True

    def size(self) -> int:
        return int(self._resolved.stat().st_size)

    def seek(self, seekBytes: int, iWhence: int = 0) -> int:
        return int(self._fp.seek(seekBytes, iWhence))

    def close(self) -> None:
        if not self._fp.closed:
            self._fp.close()

    def __enter__(self) -> "File":
        return self

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        self.close()

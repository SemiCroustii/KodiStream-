"""Fallback `StorageServer` (script.common.plugin.cache) shim backed by SQLite."""

from __future__ import annotations

import hashlib
import json
import pickle
import sqlite3
import time
from contextlib import closing
from pathlib import Path

import xbmcvfs


class StorageServer:
    """Drop-in replacement for Kodi script.common.plugin.cache StorageServer."""

    def __init__(self, table_name: str = "default", timeout: int = 24) -> None:
        self.table_name = table_name or "default"
        self.timeout_seconds = max(0, int(timeout)) * 3600
        temp_dir = Path(xbmcvfs.translatePath("special://temp"))
        temp_dir.mkdir(parents=True, exist_ok=True)
        self.db_path = temp_dir / f"storageserver_{self.table_name}.db"
        self._init_db()

    def _connect(self):
        return closing(sqlite3.connect(self.db_path))

    def _init_db(self) -> None:
        with self._connect() as conn, conn:
            conn.execute(
                "CREATE TABLE IF NOT EXISTS cache ("
                "key TEXT PRIMARY KEY, value BLOB, expires REAL)"
            )

    def get(self, name: str) -> str:
        now = time.time()
        with self._connect() as conn, conn:
            row = conn.execute(
                "SELECT value, expires FROM cache WHERE key = ?", (str(name),)
            ).fetchone()
            if not row:
                return ""
            val, expires = row
            if expires and expires < now:
                conn.execute("DELETE FROM cache WHERE key = ?", (str(name),))
                return ""
            try:
                return pickle.loads(val)
            except Exception:
                return val.decode("utf-8", errors="replace") if isinstance(val, bytes) else str(val)

    def set(self, name: str, data) -> None:
        expires = time.time() + self.timeout_seconds if self.timeout_seconds > 0 else 0.0
        blob = pickle.dumps(data)
        with self._connect() as conn, conn:
            conn.execute(
                "INSERT OR REPLACE INTO cache (key, value, expires) VALUES (?, ?, ?)",
                (str(name), blob, expires),
            )

    def delete(self, name: str) -> None:
        with self._connect() as conn, conn:
            if name.endswith("%"):
                conn.execute("DELETE FROM cache WHERE key LIKE ?", (str(name),))
            else:
                conn.execute("DELETE FROM cache WHERE key = ?", (str(name),))

    def cacheFunction(self, funct, *args):
        key_raw = f"{funct.__module__}.{funct.__name__}:{repr(args)}"
        key = hashlib.md5(key_raw.encode("utf-8", errors="replace")).hexdigest()
        now = time.time()
        with self._connect() as conn:
            row = conn.execute(
                "SELECT value, expires FROM cache WHERE key = ?", (key,)
            ).fetchone()
            if row and (not row[1] or row[1] >= now):
                try:
                    return pickle.loads(row[0])
                except Exception:
                    pass
        result = funct(*args)
        self.set(key, result)
        return result

    def setMulti(self, name: str, data: dict) -> None:
        self.set(name, json.dumps(data))

    def getMulti(self, name: str, items: list) -> list:
        raw = self.get(name)
        if not raw:
            return []
        try:
            d = json.loads(raw)
            return [d.get(k, "") for k in items]
        except Exception:
            return []

    def lock(self, name: str) -> bool:
        return True

    def unlock(self, name: str) -> bool:
        return True

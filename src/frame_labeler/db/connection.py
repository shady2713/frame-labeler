import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from threading import RLock


class Database:
    """Serialize writes through one connection and isolate reader snapshots."""

    def __init__(self, path: Path):
        self.path = Path(path).resolve()
        self._lock = RLock()
        self._writer = self._connect(str(self.path))
        try:
            mode = self._writer.execute("PRAGMA journal_mode = WAL").fetchone()[0]
            if mode != "wal":
                raise sqlite3.OperationalError(f"Unable to enable WAL, got {mode}")
        except BaseException:
            self._writer.close()
            raise

    @staticmethod
    def _connect(address: str, *, uri: bool = False) -> sqlite3.Connection:
        connection = sqlite3.connect(
            address, uri=uri, isolation_level=None, check_same_thread=False, timeout=10
        )
        try:
            connection.row_factory = sqlite3.Row
            connection.execute("PRAGMA synchronous = NORMAL")
            connection.execute("PRAGMA foreign_keys = ON")
            connection.execute("PRAGMA busy_timeout = 10000")
            connection.execute("PRAGMA temp_store = MEMORY")
            return connection
        except BaseException:
            connection.close()
            raise

    @contextmanager
    def write_tx(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            self._writer.execute("BEGIN IMMEDIATE")
            try:
                yield self._writer
                self._writer.execute("COMMIT")
            except BaseException:
                if self._writer.in_transaction:
                    self._writer.execute("ROLLBACK")
                raise

    @contextmanager
    def read_snapshot(self) -> Iterator[sqlite3.Connection]:
        reader = self._connect(f"{self.path.as_uri()}?mode=ro", uri=True)
        try:
            reader.execute("BEGIN DEFERRED")
            # Pin the snapshot even if the caller performs its first read later.
            reader.execute("SELECT name FROM sqlite_schema LIMIT 1").fetchone()
            yield reader
        finally:
            reader.close()

    def checkpoint(self) -> None:
        with self._lock:
            busy, _, _ = self._writer.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
            if busy:
                raise sqlite3.OperationalError("WAL checkpoint blocked by an open transaction")

    def close(self) -> None:
        with self._lock:
            self._writer.close()

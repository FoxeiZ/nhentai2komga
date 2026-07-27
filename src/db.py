from __future__ import annotations

import threading
from contextlib import contextmanager
from pathlib import Path
from typing import TYPE_CHECKING

from sqlalchemy import Engine, event
from sqlmodel import Session, SQLModel, create_engine

from .config import Config
from .utils.singleton import Singleton

if TYPE_CHECKING:
    from collections.abc import Generator
    from sqlite3 import Connection

    from sqlalchemy.pool import ConnectionPoolEntry


class DatabaseManager(Singleton):
    """Singleton class to manage the database connection and sessions."""

    _engine: Engine | None = None

    def __init__(self) -> None:
        super().__init__()
        self._lock = threading.RLock()
        self._filepath = Config.database_path
        Path(self._filepath).parent.mkdir(parents=True, exist_ok=True)
        self._engine = create_engine(
            f"sqlite:///{self._filepath}",
            echo=False,
            connect_args={
                "check_same_thread": False,
                "timeout": 10,
            },
        )
        event.listen(self._engine, "connect", self._pragma_params)
        self.create_tables()

    @staticmethod
    def _pragma_params(dbapi_connection: Connection, _connection_record: ConnectionPoolEntry) -> None:
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA journal_mode=WAL;")
        cursor.execute("PRAGMA synchronous=NORMAL;")
        cursor.execute("PRAGMA busy_timeout=5000;")
        cursor.close()

    def get_lock(self) -> threading.RLock:
        return self._lock

    def get_session(self) -> Session:
        """get a new database session, make sure to close it after use"""
        if self._engine is None:
            raise RuntimeError("Database engine is not initialized.")
        return Session(self._engine)

    @contextmanager
    def session_scope(self) -> Generator[Session]:
        """thread-safe context manager for database sessions"""
        if self._engine is None:
            raise RuntimeError("Database engine is not initialized.")
        with Session(self._engine) as session:
            yield session

    def create_tables(self) -> None:
        with self._lock:
            if self._engine is None:
                raise RuntimeError("Database engine is not initialized.")
            SQLModel.metadata.create_all(self._engine)

    def close(self) -> None:
        with self._lock:
            if self._engine is not None:
                self._engine.dispose()
                self._engine = None


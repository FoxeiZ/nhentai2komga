import threading
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path

from sqlalchemy import Engine
from sqlmodel import Session, SQLModel, create_engine

from .config import Config
from .utils.singleton import Singleton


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
            connect_args={"check_same_thread": False},
        )
        self.create_tables()

    def get_lock(self) -> threading.RLock:
        return self._lock

    def get_session(self) -> Session:
        """get a new database session, make sure to close it after use"""
        with self._lock:
            if self._engine is None:
                raise RuntimeError("Database engine is not initialized.")
            return Session(self._engine)

    @contextmanager
    def session_scope(self) -> Generator[Session]:
        """thread-safe context manager for database sessions"""
        with self._lock:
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

from __future__ import annotations

from contextlib import asynccontextmanager, contextmanager
from pathlib import Path
from typing import TYPE_CHECKING, Any

from sqlalchemy import event
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine
from sqlmodel import Session, SQLModel
from sqlmodel.ext.asyncio.session import AsyncSession

from .config import Config
from .utils.logger import get_logger
from .utils.singleton import Singleton

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Generator
    from sqlite3 import Connection

    from sqlalchemy.pool import ConnectionPoolEntry


class DatabaseManager(Singleton):
    """Singleton class to manage the database connection and sessions."""

    _engine: AsyncEngine | None = None

    def __init__(self) -> None:
        super().__init__()
        self._logger = get_logger("DatabaseManager")
        self._filepath = Config.database_path
        Path(self._filepath).parent.mkdir(parents=True, exist_ok=True)
        self._engine = self._build_engine()

    def _build_engine(self) -> AsyncEngine:
        engine = create_async_engine(
            f"sqlite+aiosqlite:///{self._filepath}",
            echo=False,
            connect_args={
                "check_same_thread": False,
                "timeout": 10,
            },
        )
        event.listen(engine.sync_engine, "connect", self._on_connect)
        return engine

    def _on_connect(self, dbapi_connection: Connection, _connection_record: ConnectionPoolEntry) -> None:
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA journal_mode=WAL;")
        cursor.execute("PRAGMA synchronous=NORMAL;")
        cursor.execute("PRAGMA busy_timeout=5000;")
        cursor.close()

    async def ensure_initialized(self) -> None:
        if self._engine is None:
            self._engine = self._build_engine()
        await self.create_tables()

    def get_session(self) -> AsyncSession:
        if self._engine is None:
            raise RuntimeError("Database engine is not initialized.")
        return AsyncSession(self._engine, expire_on_commit=False)

    def get_sync_session(self) -> Session:
        if self._engine is None:
            raise RuntimeError("Database engine is not initialized.")
        return Session(self._engine.sync_engine, expire_on_commit=False)

    @contextmanager
    def session_scope_sync(
        self, commit: bool = True, raise_on_error: bool = True, rollback_on_error: bool = True
    ) -> Generator[Session, None, None]:
        if self._engine is None:
            raise RuntimeError("Database engine is not initialized.")

        with self.get_sync_session() as session:
            try:
                yield session
                if commit:
                    session.commit()
            except Exception:
                if rollback_on_error:
                    session.rollback()
                self._logger.exception("Session rollback due to exception.")
                if raise_on_error:
                    raise

    @asynccontextmanager
    async def session_scope(
        self, commit: bool = True, raise_on_error: bool = True, rollback_on_error: bool = True
    ) -> AsyncGenerator[AsyncSession, None]:
        if self._engine is None:
            raise RuntimeError("Database engine is not initialized.")

        async with self.get_session() as session:
            try:
                yield session
                if commit:
                    await session.commit()
            except Exception:
                if rollback_on_error:
                    await session.rollback()
                self._logger.exception("Session rollback due to exception.")
                if raise_on_error:
                    raise

    async def create_tables(self) -> None:
        if self._engine is None:
            raise RuntimeError("Database engine is not initialized.")

        async with self._engine.begin() as conn:
            await conn.run_sync(SQLModel.metadata.create_all)

    async def close(self) -> None:
        if self._engine is not None:
            await self._engine.dispose()
            self._engine = None

    async def __aenter__(self) -> DatabaseManager:
        await self.ensure_initialized()
        return self

    async def __aexit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        await self.close()

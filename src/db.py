from __future__ import annotations

from contextlib import asynccontextmanager
from pathlib import Path
from typing import TYPE_CHECKING, Any

from sqlalchemy import event, text
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine
from sqlmodel import SQLModel
from sqlmodel.ext.asyncio.session import AsyncSession

from .config import Config
from .utils.logger import get_logger
from .utils.singleton import Singleton

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator
    from sqlite3 import Connection

    from sqlalchemy.engine import Connection as SAConnection
    from sqlalchemy.pool import ConnectionPoolEntry


def _table_columns(sync_conn: SAConnection, table_name: str) -> set[str]:
    rows = sync_conn.execute(text(f"PRAGMA table_info({table_name})")).fetchall()
    return {str(row[1]) for row in rows}


def _migrate_user_id_columns(sync_conn: SAConnection) -> None:
    progress_cols = _table_columns(sync_conn, "book_read_progress")
    if progress_cols and "user_id" not in progress_cols:
        # rebuild table so SQLite upgrades primary key to (user_id, book_id) without losing rows
        sync_conn.execute(
            text(
                """
                CREATE TABLE book_read_progress_v2 (
                    user_id VARCHAR NOT NULL DEFAULT 'default',
                    book_id VARCHAR NOT NULL,
                    page INTEGER NOT NULL DEFAULT 1,
                    completed BOOLEAN NOT NULL DEFAULT 0,
                    device_id VARCHAR NOT NULL DEFAULT 'nhentai2komga',
                    device_name VARCHAR NOT NULL DEFAULT 'nhentai2komga',
                    read_date VARCHAR NOT NULL,
                    created VARCHAR NOT NULL,
                    last_modified VARCHAR NOT NULL,
                    PRIMARY KEY (user_id, book_id)
                )
                """
            )
        )
        sync_conn.execute(
            text(
                """
                INSERT INTO book_read_progress_v2 (
                    user_id, book_id, page, completed, device_id, device_name,
                    read_date, created, last_modified
                )
                SELECT
                    'default', book_id, page, completed, device_id, device_name,
                    read_date, created, last_modified
                FROM book_read_progress
                """
            )
        )
        sync_conn.execute(text("DROP TABLE book_read_progress"))
        sync_conn.execute(text("ALTER TABLE book_read_progress_v2 RENAME TO book_read_progress"))

    readlist_cols = _table_columns(sync_conn, "readlist")
    if readlist_cols and "user_id" not in readlist_cols:
        sync_conn.execute(text("ALTER TABLE readlist ADD COLUMN user_id VARCHAR NOT NULL DEFAULT 'default'"))
        sync_conn.execute(text("CREATE INDEX IF NOT EXISTS ix_readlist_user_id ON readlist (user_id)"))


def _migrate_download_job_columns(sync_conn: SAConnection) -> None:
    cols = _table_columns(sync_conn, "download_job")
    if cols and "stale_refresh_attempts" not in cols:
        sync_conn.execute(text("ALTER TABLE download_job ADD COLUMN stale_refresh_attempts INTEGER NOT NULL DEFAULT 0"))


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
            await conn.run_sync(_migrate_user_id_columns)
            await conn.run_sync(_migrate_download_job_columns)

    async def close(self) -> None:
        if self._engine is not None:
            await self._engine.dispose()
            self._engine = None

    async def __aenter__(self) -> DatabaseManager:
        await self.ensure_initialized()
        return self

    async def __aexit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        await self.close()

# pyright: reportPrivateUsage=false
from __future__ import annotations

import base64
import json
import sqlite3
from pathlib import Path
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, patch

from sqlalchemy import create_engine

from src.client.nhentai import NhentaiClientWithCache
from src.config import Config
from src.db import _migrate_user_id_columns

from .conftest import make_test_gallery

if TYPE_CHECKING:
    from fastapi.testclient import TestClient


def _basic_header(username: str, password: str) -> dict[str, str]:
    token = base64.b64encode(f"{username}:{password}".encode()).decode("ascii")
    return {"Authorization": f"Basic {token}"}


def test_users_me_default_unconfigured_matches_openapi(client: TestClient) -> None:
    spec = json.loads(Path("komga-openapi.json").read_text(encoding="utf-8"))
    required_fields = spec["components"]["schemas"]["UserDto"]["required"]

    old_users = Config.auth_users
    old_key = Config.api_key
    Config.set("AUTH_USERS", None)
    Config.set("API_KEY", None)
    try:
        resp = client.get("/api/v2/users/me")
        assert resp.status_code == 200
        body = resp.json()
        for field in required_fields:
            assert field in body
        assert body["id"] == "default"
        assert body["sharedAllLibraries"] is True
    finally:
        Config.set("AUTH_USERS", old_users)
        Config.set("API_KEY", old_key)


def test_multi_user_auth_and_state_isolation(client: TestClient) -> None:
    users_json = json.dumps(
        {
            "alice": {"password": "pw-alice", "api_key": "key-alice", "email": "alice@example.test"},
            "bob": {"password": "pw-bob", "api_key": "key-bob", "email": "bob@example.test"},
        }
    )
    old_users = Config.auth_users
    old_key = Config.api_key
    Config.set("AUTH_USERS", users_json)
    Config.set("API_KEY", None)
    gid = 600001
    gallery = make_test_gallery(
        gid,
        title="MultiUser Test",
        pages=[
            {
                "number": i,
                "path": f"g/{i}.jpg",
                "width": 100,
                "height": 100,
                "thumbnail": "",
                "thumbnail_width": 50,
                "thumbnail_height": 50,
            }
            for i in range(1, 5)
        ],
    )
    alice_key = {"X-API-Key": "key-alice"}
    bob_basic = _basic_header("bob", "pw-bob")
    bob_email_basic = _basic_header("bob@example.test", "pw-bob")
    try:
        unauth = client.get("/api/v2/users/me")
        assert unauth.status_code == 401
        assert "www-authenticate" in {k.lower() for k in unauth.headers}

        bad = client.get("/api/v2/users/me", headers={"X-API-Key": "wrong"})
        assert bad.status_code == 401

        assert client.get("/api/v2/users/me", headers=alice_key).json()["id"] == "alice"
        assert client.get("/api/v2/users/me", headers=bob_basic).json()["id"] == "bob"
        assert client.get("/api/v2/users/me", headers=bob_email_basic).json()["id"] == "bob"

        with patch.object(NhentaiClientWithCache, "get_gallery", new_callable=AsyncMock, return_value=gallery):
            # alice marks page 3; bob stays unread
            assert (
                client.patch(f"/api/v1/books/{gid}/read-progress", json={"page": 3}, headers=alice_key).status_code
                == 204
            )
            alice_book = client.get(f"/api/v1/series/{gid}/books", headers=alice_key).json()["content"][0]
            bob_book = client.get(f"/api/v1/series/{gid}/books", headers=bob_basic).json()["content"][0]
            assert alice_book["readProgress"]["page"] == 3
            assert alice_book["readProgress"]["completed"] is False
            assert "readProgress" not in bob_book

            # bob marks completed; alice remains in progress at page 3
            assert (
                client.patch(
                    f"/api/v1/books/{gid}/read-progress", json={"completed": True}, headers=bob_basic
                ).status_code
                == 204
            )
            alice_series = client.get(f"/api/v1/series/{gid}", headers=alice_key).json()
            bob_series = client.get(f"/api/v1/series/{gid}", headers=bob_basic).json()
            assert alice_series["booksInProgressCount"] == 1
            assert bob_series["booksReadCount"] == 1

            # alice creates a readlist; bob cannot see or modify it
            created = client.post(
                "/api/v1/readlists",
                json={"name": "Alice Only", "summary": "", "ordered": True, "bookIds": [str(gid)]},
                headers=alice_key,
            )
            assert created.status_code == 200
            rl_id = created.json()["id"]
            assert all(
                item["id"] != rl_id for item in client.get("/api/v1/readlists", headers=bob_basic).json()["content"]
            )
            assert client.get(f"/api/v1/readlists/{rl_id}", headers=bob_basic).status_code == 404
            assert (
                client.patch(f"/api/v1/readlists/{rl_id}", json={"name": "Hijack"}, headers=bob_basic).status_code
                == 404
            )
            assert client.delete(f"/api/v1/readlists/{rl_id}", headers=bob_basic).status_code == 404
            assert client.delete(f"/api/v1/readlists/{rl_id}", headers=alice_key).status_code == 204
            assert client.delete(f"/api/v1/books/{gid}/read-progress", headers=alice_key).status_code == 204
            assert client.delete(f"/api/v1/books/{gid}/read-progress", headers=bob_basic).status_code == 204
    finally:
        Config.set("AUTH_USERS", old_users)
        Config.set("API_KEY", old_key)


def test_legacy_sqlite_migration_adds_user_id_and_preserves_rows(tmp_path: Path) -> None:
    db_file = tmp_path / "legacy.db"
    conn = sqlite3.connect(db_file)
    conn.execute(
        """
        CREATE TABLE book_read_progress (
            book_id VARCHAR NOT NULL PRIMARY KEY,
            page INTEGER NOT NULL DEFAULT 1,
            completed BOOLEAN NOT NULL DEFAULT 0,
            device_id VARCHAR NOT NULL DEFAULT 'nhentai2komga',
            device_name VARCHAR NOT NULL DEFAULT 'nhentai2komga',
            read_date VARCHAR NOT NULL,
            created VARCHAR NOT NULL,
            last_modified VARCHAR NOT NULL
        )
        """
    )
    conn.execute(
        """
        INSERT INTO book_read_progress VALUES (
            '12345', 7, 1, 'dev', 'dev', '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z'
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE readlist (
            id VARCHAR NOT NULL PRIMARY KEY,
            name VARCHAR NOT NULL,
            summary VARCHAR NOT NULL DEFAULT '',
            ordered BOOLEAN NOT NULL DEFAULT 1,
            filtered BOOLEAN NOT NULL DEFAULT 0,
            created_date VARCHAR NOT NULL,
            last_modified_date VARCHAR NOT NULL
        )
        """
    )
    conn.execute(
        """
        INSERT INTO readlist VALUES (
            'rl-old', 'Legacy List', '', 1, 0, '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z'
        )
        """
    )
    conn.commit()
    conn.close()

    engine = create_engine(f"sqlite:///{db_file}")
    try:
        with engine.begin() as sa_conn:
            _migrate_user_id_columns(sa_conn)
            # idempotent second run
            _migrate_user_id_columns(sa_conn)
    finally:
        engine.dispose()

    conn = sqlite3.connect(db_file)
    try:
        rows = conn.execute("SELECT user_id, book_id, page, completed FROM book_read_progress").fetchall()
        assert rows == [("default", "12345", 7, 1)]

        # composite primary key now allows same book_id for a second user
        conn.execute(
            """
            INSERT INTO book_read_progress VALUES (
                'alice', '12345', 2, 0, 'dev', 'dev',
                '2026-01-02T00:00:00Z', '2026-01-02T00:00:00Z', '2026-01-02T00:00:00Z'
            )
            """
        )
        assert conn.execute("SELECT COUNT(*) FROM book_read_progress").fetchone()[0] == 2

        rl_rows = conn.execute("SELECT id, user_id, name FROM readlist").fetchall()
        assert rl_rows == [("rl-old", "default", "Legacy List")]
    finally:
        conn.close()

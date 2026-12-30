# pyright: reportPrivateUsage=false
from __future__ import annotations

import base64
import json
import secrets
import sqlite3
from pathlib import Path
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, patch

from sqlalchemy import create_engine

from src.client.nhentai import NhentaiClientWithCache
from src.config import Config
from src.db import _migrate_user_id_columns
from src.utils.auth import (
    ADMIN_USER_ID,
    create_api_key,
    create_user,
    delete_user,
    ensure_bootstrap_admin,
)

from .conftest import make_test_gallery

if TYPE_CHECKING:
    from fastapi.testclient import TestClient


def _basic_header(username: str, password: str) -> dict[str, str]:
    token = base64.b64encode(f"{username}:{password}".encode()).decode("ascii")
    return {"Authorization": f"Basic {token}"}


def test_users_me_default_unconfigured_matches_openapi(client: TestClient) -> None:
    spec = json.loads(Path("komga-openapi.json").read_text(encoding="utf-8"))
    required_fields = spec["components"]["schemas"]["UserDto"]["required"]

    old_enabled = Config.auth_enabled
    old_key = Config.api_key
    Config.set("AUTH_ENABLED", False)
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
        Config.set("AUTH_ENABLED", old_enabled)
        Config.set("API_KEY", old_key)


async def test_sqlite_multi_user_auth_and_state_isolation(client: TestClient) -> None:
    old_enabled = Config.auth_enabled
    old_key = Config.api_key
    Config.set("AUTH_ENABLED", True)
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
    created_users: list[str] = []
    try:
        admin_pw = await ensure_bootstrap_admin()
        assert admin_pw is not None or (await ensure_bootstrap_admin()) is None

        await create_user("alice-u1", "pw-alice-1", email="alice-u1@example.test")
        created_users.append("alice-u1")
        await create_user("bob-u1", "pw-bob-1", email="bob-u1@example.test")
        created_users.append("bob-u1")

        alice_key_dto = await create_api_key("alice-u1", "mihon-phone")
        alice_key = {"X-API-Key": alice_key_dto["key"]}
        bob_basic = _basic_header("bob-u1", "pw-bob-1")
        bob_email_basic = _basic_header("bob-u1@example.test", "pw-bob-1")

        unauth = client.get("/api/v2/users/me")
        assert unauth.status_code == 401
        assert "www-authenticate" in {k.lower() for k in unauth.headers}

        bad = client.get("/api/v2/users/me", headers={"X-API-Key": "wrong"})
        assert bad.status_code == 401

        assert client.get("/api/v2/users/me", headers=alice_key).json()["id"] == "alice-u1"
        assert client.get("/api/v2/users/me", headers=bob_basic).json()["id"] == "bob-u1"
        assert client.get("/api/v2/users/me", headers=bob_email_basic).json()["id"] == "bob-u1"

        with patch.object(NhentaiClientWithCache, "get_gallery", new_callable=AsyncMock, return_value=gallery):
            assert (
                client.patch(f"/api/v1/books/{gid}/read-progress", json={"page": 3}, headers=alice_key).status_code
                == 204
            )
            alice_book = client.get(f"/api/v1/series/{gid}/books", headers=alice_key).json()["content"][0]
            bob_book = client.get(f"/api/v1/series/{gid}/books", headers=bob_basic).json()["content"][0]
            assert alice_book["readProgress"]["page"] == 3
            assert alice_book["readProgress"]["completed"] is False
            assert "readProgress" not in bob_book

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
        for uid in created_users:
            await delete_user(uid)
        assert ADMIN_USER_ID == "admin"
        Config.set("AUTH_ENABLED", old_enabled)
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
            _migrate_user_id_columns(sa_conn)
    finally:
        engine.dispose()

    conn = sqlite3.connect(db_file)
    try:
        rows = conn.execute("SELECT user_id, book_id, page, completed FROM book_read_progress").fetchall()
        assert rows == [("default", "12345", 7, 1)]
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


async def test_admin_user_crud_api_keys_and_password_endpoints(client: TestClient) -> None:
    spec = json.loads(Path("komga-openapi.json").read_text(encoding="utf-8"))
    api_key_required = spec["components"]["schemas"]["ApiKeyDto"]["required"]

    old_enabled = Config.auth_enabled
    old_key = Config.api_key
    Config.set("AUTH_ENABLED", True)
    Config.set("API_KEY", None)

    admin_pw = await ensure_bootstrap_admin()
    if admin_pw is None:
        # existing admin row from earlier session test: create a temporary admin account
        admin_secret = secrets.token_urlsafe(12)
        await create_user("mgr-admin", admin_secret, email="mgr-admin@example.test", roles=("USER", "ADMIN"))
        admin_id = "mgr-admin"
    else:
        admin_id = ADMIN_USER_ID
        admin_secret = admin_pw

    admin_hdr = _basic_header(admin_id, admin_secret)
    try:
        # auth status
        status_resp = client.get("/api/v1/admin/auth-status", headers=admin_hdr)
        assert status_resp.status_code == 200
        assert status_resp.json()["authEnabled"] is True
        assert status_resp.json()["isAdmin"] is True

        # admin creates regular user
        create_resp = client.post(
            "/api/v1/admin/users",
            json={"username": "carol", "password": "pw-carol-1", "email": "carol@example.test", "role": "USER"},
            headers=admin_hdr,
        )
        assert create_resp.status_code == 201
        assert "password_hash" not in create_resp.json()
        assert create_resp.json()["id"] == "carol"

        # duplicate rejected with 409
        dup_resp = client.post(
            "/api/v1/admin/users",
            json={"username": "carol", "password": "pw-carol-2"},
            headers=admin_hdr,
        )
        assert dup_resp.status_code == 409

        # cannot delete root admin
        assert client.delete("/api/v1/admin/users/admin", headers=admin_hdr).status_code == 400

        # non-admin cannot access admin user CRUD or edit roles
        carol_hdr = _basic_header("carol", "pw-carol-1")
        assert client.get("/api/v1/admin/users", headers=carol_hdr).status_code == 403
        assert client.delete("/api/v1/admin/users/carol", headers=carol_hdr).status_code == 403
        assert (
            client.patch("/api/v1/admin/users/carol/roles", json={"roles": ["ADMIN"]}, headers=carol_hdr).status_code
            == 403
        )

        # admin updates carol roles/permissions and invalid updates are rejected
        assert client.patch("/api/v1/admin/users/carol/roles", json={"roles": []}, headers=admin_hdr).status_code == 400
        assert (
            client.patch("/api/v1/admin/users/carol/roles", json={"roles": ["BOGUS"]}, headers=admin_hdr).status_code
            == 400
        )
        assert (
            client.patch("/api/v1/admin/users/admin/roles", json={"roles": ["USER"]}, headers=admin_hdr).status_code
            == 400
        )
        assert (
            client.patch(
                "/api/v1/admin/users/missing-user/roles", json={"roles": ["READ"]}, headers=admin_hdr
            ).status_code
            == 404
        )
        role_resp = client.patch("/api/v1/admin/users/carol/roles", json={"roles": ["READ"]}, headers=admin_hdr)
        assert role_resp.status_code == 200
        assert role_resp.json()["roles"] == ["READ"]
        assert client.post("/api/v1/downloads/999991/cancel", headers=carol_hdr).status_code == 403

        role_resp = client.patch(
            "/api/v1/admin/users/carol/roles", json={"roles": ["READ", "DOWNLOAD"]}, headers=admin_hdr
        )
        assert role_resp.status_code == 200
        assert role_resp.json()["roles"] == ["READ", "DOWNLOAD"]
        assert client.post("/api/v1/downloads/999991/cancel", headers=carol_hdr).status_code == 200

        # admin lists users
        listed = client.get("/api/v1/admin/users", headers=admin_hdr)
        assert listed.status_code == 200
        assert "carol" in {u["id"] for u in listed.json()}

        # carol creates, lists (masked), uses, and revokes an API key
        key_resp = client.post("/api/v2/users/me/api-keys", json={"comment": "tablet"}, headers=carol_hdr)
        assert key_resp.status_code == 200
        key_body = key_resp.json()
        for field in api_key_required:
            assert field in key_body
        raw_key = key_body["key"]
        key_id = key_body["id"]
        assert raw_key.startswith("nh2k_")

        keys_list = client.get("/api/v2/users/me/api-keys", headers=carol_hdr).json()
        matching = [k for k in keys_list if k["id"] == key_id]
        assert len(matching) == 1
        assert matching[0]["key"] != raw_key
        assert "..." in matching[0]["key"]

        assert client.get("/api/v2/users/me", headers={"X-API-Key": raw_key}).json()["id"] == "carol"
        assert client.delete(f"/api/v2/users/me/api-keys/{key_id}", headers=carol_hdr).status_code == 204
        assert client.get("/api/v2/users/me", headers={"X-API-Key": raw_key}).status_code == 401

        # carol changes own password
        assert (
            client.post(
                "/api/v2/users/me/password",
                json={"currentPassword": "wrong", "newPassword": "pw-carol-new"},
                headers=carol_hdr,
            ).status_code
            == 400
        )
        assert (
            client.post(
                "/api/v2/users/me/password",
                json={"currentPassword": "pw-carol-1", "newPassword": "pw-carol-new"},
                headers=carol_hdr,
            ).status_code
            == 204
        )
        assert client.get("/api/v2/users/me", headers=carol_hdr).status_code == 401
        carol_new_hdr = _basic_header("carol", "pw-carol-new")
        assert client.get("/api/v2/users/me", headers=carol_new_hdr).json()["id"] == "carol"

        # admin resets carol password
        assert (
            client.post(
                "/api/v1/admin/users/carol/reset-password",
                json={"newPassword": "pw-carol-reset"},
                headers=admin_hdr,
            ).status_code
            == 204
        )
        assert client.get("/api/v2/users/me", headers=_basic_header("carol", "pw-carol-reset")).status_code == 200

        # admin deletes carol
        assert client.delete("/api/v1/admin/users/carol", headers=admin_hdr).status_code == 204
        assert client.get("/api/v2/users/me", headers=_basic_header("carol", "pw-carol-reset")).status_code == 401
    finally:
        await delete_user("carol")
        if admin_id == "mgr-admin":
            await delete_user("mgr-admin")
        Config.set("AUTH_ENABLED", old_enabled)
        Config.set("API_KEY", old_key)


def test_admin_page_serves_html_and_requires_auth_when_enabled(client: TestClient) -> None:
    old_enabled = Config.auth_enabled
    old_key = Config.api_key
    Config.set("AUTH_ENABLED", False)
    Config.set("API_KEY", None)
    try:
        resp = client.get("/admin")
        assert resp.status_code == 200
        assert "text/html" in resp.headers["content-type"]
        assert "/api/v1/admin/users" in resp.text
        assert "/roles" in resp.text
        assert "/api/v2/users/me/api-keys" in resp.text
        assert "/admin/logout" in resp.text
        assert "/cdn-cgi/access/logout" in resp.text
        assert "[hidden] { display: none !important; }" in resp.text

        assert Path("src/templates/admin.html").is_file()
        for method in ("GET", "POST"):
            logout_resp = client.request(method, "/admin/logout")
            assert logout_resp.status_code == 401
            assert logout_resp.headers.get("www-authenticate") == 'Basic realm="nhentai2komga"'
            assert logout_resp.headers.get("cache-control") == "no-store"

        Config.set("AUTH_ENABLED", True)
        assert client.get("/admin").status_code == 401
    finally:
        Config.set("AUTH_ENABLED", old_enabled)
        Config.set("API_KEY", old_key)

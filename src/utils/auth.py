from __future__ import annotations

import asyncio
import base64
import binascii
import hashlib
import hmac
import secrets
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Annotated

from fastapi import Depends, HTTPException, Request
from sqlalchemy import delete
from sqlalchemy.exc import IntegrityError
from sqlmodel import col, or_, select

from ..config import Config
from ..db import DatabaseManager
from ..enums import Permission
from ..models import UserAccount, UserApiKey
from .logger import get_logger

if TYPE_CHECKING:
    from collections.abc import Callable

    from .._types.auth import ManagedUserDto
    from .._types.komga import ApiKeyDto, UserDto

logger = get_logger(__name__)

DEFAULT_USER_ID = "default"
ADMIN_USER_ID = "admin"
_DEFAULT_ROLES = ("USER", "ADMIN")
_ROLE_PERMISSIONS: dict[str, frozenset[Permission]] = {
    "USER": frozenset({Permission.READ, Permission.DOWNLOAD}),
    "ADMIN": frozenset(Permission),
}
ALLOWED_ROLE_TOKENS: frozenset[str] = frozenset({*_ROLE_PERMISSIONS.keys(), *(p.value for p in Permission)})
_SCRYPT_N = 16384
_SCRYPT_R = 8
_SCRYPT_P = 1


def _now_iso() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _hash_password(password: str, salt_hex: str) -> str:
    salt_bytes = bytes.fromhex(salt_hex)
    derived = hashlib.scrypt(password.encode("utf-8"), salt=salt_bytes, n=_SCRYPT_N, r=_SCRYPT_R, p=_SCRYPT_P)
    return derived.hex()


def _verify_password(password: str, salt_hex: str, expected_hash_hex: str) -> bool:
    computed_hash = _hash_password(password, salt_hex)
    return hmac.compare_digest(computed_hash, expected_hash_hex)


def hash_api_key(raw_key: str) -> str:
    return hashlib.sha256(raw_key.encode("utf-8")).hexdigest()


def _mask_api_key(raw_key: str) -> str:
    if len(raw_key) <= 10:
        return "****"
    return f"{raw_key[:4]}...{raw_key[-4:]}"


def _parse_roles(raw_roles: str) -> tuple[str, ...]:
    roles = tuple(part.strip().upper() for part in raw_roles.split(",") if part.strip())
    return roles or ("USER",)


def normalize_roles(roles: list[str] | tuple[str, ...]) -> tuple[str, ...]:
    normalized = tuple(dict.fromkeys(r.strip().upper() for r in roles if r.strip()))
    if not normalized:
        raise ValueError("at least one role or permission is required")
    invalid = [token for token in normalized if token not in ALLOWED_ROLE_TOKENS]
    if invalid:
        raise ValueError(f"invalid role or permission: {', '.join(invalid)}")
    return normalized


def _permissions_for_roles(roles: tuple[str, ...]) -> frozenset[Permission]:
    granted: set[Permission] = set()
    for token in roles:
        normalized = token.strip().upper()
        if role_perms := _ROLE_PERMISSIONS.get(normalized):
            granted.update(role_perms)
        else:
            try:
                granted.add(Permission(normalized))
            except ValueError:
                continue
    return frozenset(granted)


@dataclass(frozen=True, slots=True)
class AuthUser:
    id: str
    email: str
    roles: tuple[str, ...] = ("USER",)

    @property
    def permissions(self) -> frozenset[Permission]:
        return _permissions_for_roles(self.roles)

    def has_permission(self, permission: Permission) -> bool:
        perms = self.permissions
        return Permission.ADMIN in perms or permission in perms

    @property
    def is_admin(self) -> bool:
        return self.has_permission(Permission.ADMIN)

    def to_dto(self) -> UserDto:
        return {
            "id": self.id,
            "email": self.email,
            "roles": list(self.roles),
            "sharedAllLibraries": True,
            "sharedLibrariesIds": [],
            "labelsAllow": [],
            "labelsExclude": [],
        }


def _default_user() -> AuthUser:
    return AuthUser(
        id=DEFAULT_USER_ID,
        email=f"{DEFAULT_USER_ID}@localhost",
        roles=_DEFAULT_ROLES,
    )


def _row_to_auth_user(row: UserAccount) -> AuthUser:
    return AuthUser(id=row.id, email=row.email, roles=_parse_roles(row.roles))


def _row_to_managed_dto(row: UserAccount) -> ManagedUserDto:
    return {
        "id": row.id,
        "email": row.email,
        "roles": list(_parse_roles(row.roles)),
        "createdAt": row.created_at,
        "updatedAt": row.updated_at,
    }


def _key_row_to_dto(row: UserApiKey, *, raw_key: str | None = None) -> ApiKeyDto:
    return {
        "id": row.id,
        "userId": row.user_id,
        "key": raw_key if raw_key is not None else row.key_preview,
        "comment": row.comment,
        "createdDate": row.created_at,
        "lastModifiedDate": row.last_modified_at,
    }


async def ensure_bootstrap_admin() -> str | None:
    """create initial admin user with a random password when AUTH_ENABLED is true and admin is missing"""
    if not Config.auth_enabled:
        return None
    db = DatabaseManager()
    async with db.session_scope() as session:
        existing = (await session.exec(select(UserAccount).where(UserAccount.id == ADMIN_USER_ID))).first()
        if existing is not None:
            return None

    admin_password = secrets.token_urlsafe(16)
    await create_user(
        ADMIN_USER_ID,
        admin_password,
        email=f"{ADMIN_USER_ID}@localhost",
        roles=("USER", "ADMIN"),
    )
    logger.warning("created initial admin account; username=%s password=%s", ADMIN_USER_ID, admin_password)
    return admin_password


async def create_user(
    username: str,
    password: str,
    *,
    email: str | None = None,
    roles: tuple[str, ...] = ("USER",),
) -> ManagedUserDto:
    clean_id = username.strip()
    if len(clean_id) < 3:
        raise ValueError("username must be at least 3 characters long")
    if len(password) < 6:
        raise ValueError("password must be at least 6 characters long")
    clean_email = (email or f"{clean_id}@localhost").strip().lower()
    if not clean_email:
        raise ValueError("email must not be empty")
    normalized_roles = normalize_roles(roles)

    salt_hex = secrets.token_hex(16)
    password_hash = await asyncio.to_thread(_hash_password, password, salt_hex)
    now_iso = _now_iso()

    db = DatabaseManager()
    try:
        async with db.session_scope() as session:
            dup_stmt = select(UserAccount).where(
                or_(col(UserAccount.id) == clean_id, col(UserAccount.email) == clean_email)
            )
            if (await session.exec(dup_stmt)).first() is not None:
                raise ValueError(f"user '{clean_id}' or email '{clean_email}' already exists")
            row = UserAccount(
                id=clean_id,
                email=clean_email,
                password_hash=password_hash,
                salt=salt_hex,
                roles=",".join(normalized_roles),
                created_at=now_iso,
                updated_at=now_iso,
            )
            session.add(row)
            await session.flush()
            return _row_to_managed_dto(row)
    except IntegrityError as exc:
        raise ValueError(f"user '{clean_id}' or email '{clean_email}' already exists") from exc


async def list_users() -> list[ManagedUserDto]:
    db = DatabaseManager()
    async with db.session_scope() as session:
        rows = (await session.exec(select(UserAccount).order_by(UserAccount.created_at.asc()))).all()  # type: ignore[attr-defined]
    return [_row_to_managed_dto(row) for row in rows]


async def get_user_by_id(user_id: str) -> ManagedUserDto | None:
    db = DatabaseManager()
    async with db.session_scope() as session:
        row = (await session.exec(select(UserAccount).where(UserAccount.id == user_id))).first()
    return _row_to_managed_dto(row) if row is not None else None


async def update_user_roles(user_id: str, roles: list[str] | tuple[str, ...]) -> ManagedUserDto | None:
    normalized = normalize_roles(roles)
    if user_id == ADMIN_USER_ID and "ADMIN" not in normalized:
        raise ValueError("cannot remove ADMIN role from root admin user")
    now_iso = _now_iso()

    db = DatabaseManager()
    async with db.session_scope() as session:
        row = (await session.exec(select(UserAccount).where(UserAccount.id == user_id))).first()
        if row is None:
            return None
        row.roles = ",".join(normalized)
        row.updated_at = now_iso
        await session.flush()
        return _row_to_managed_dto(row)


async def update_password(user_id: str, new_password: str) -> bool:
    if len(new_password) < 6:
        raise ValueError("password must be at least 6 characters long")
    salt_hex = secrets.token_hex(16)
    password_hash = await asyncio.to_thread(_hash_password, new_password, salt_hex)
    now_iso = _now_iso()

    db = DatabaseManager()
    async with db.session_scope() as session:
        row = (await session.exec(select(UserAccount).where(UserAccount.id == user_id))).first()
        if row is None:
            return False
        row.salt = salt_hex
        row.password_hash = password_hash
        row.updated_at = now_iso
        return True


async def delete_user(user_id: str) -> bool:
    if user_id == ADMIN_USER_ID:
        raise ValueError("cannot delete root admin user")
    db = DatabaseManager()
    async with db.session_scope() as session:
        row = (await session.exec(select(UserAccount).where(UserAccount.id == user_id))).first()
        if row is None:
            return False
        await session.exec(delete(UserApiKey).where(UserApiKey.user_id == user_id))  # type: ignore[arg-type]
        await session.exec(delete(UserAccount).where(UserAccount.id == user_id))  # type: ignore[arg-type]
        return True


async def authenticate_password(identifier: str, password: str) -> AuthUser | None:
    clean_identifier = identifier.strip()
    if not clean_identifier:
        return None
    db = DatabaseManager()
    async with db.session_scope() as session:
        stmt = select(UserAccount).where(
            or_(col(UserAccount.id) == clean_identifier, col(UserAccount.email) == clean_identifier.lower())
        )
        row = (await session.exec(stmt)).first()
    if row is None:
        return None
    ok = await asyncio.to_thread(_verify_password, password, row.salt, row.password_hash)
    return _row_to_auth_user(row) if ok else None


async def create_api_key(user_id: str, comment: str) -> ApiKeyDto:
    clean_comment = comment.strip()
    if not clean_comment:
        raise ValueError("comment must not be empty")
    raw_key = f"nh2k_{secrets.token_urlsafe(24)}"
    key_id = uuid.uuid4().hex[:16]
    now_iso = _now_iso()

    db = DatabaseManager()
    async with db.session_scope() as session:
        owner = (await session.exec(select(UserAccount).where(UserAccount.id == user_id))).first()
        if owner is None:
            raise LookupError("user account does not exist")
        row = UserApiKey(
            id=key_id,
            user_id=user_id,
            comment=clean_comment,
            key_hash=hash_api_key(raw_key),
            key_preview=_mask_api_key(raw_key),
            created_at=now_iso,
            last_modified_at=now_iso,
        )
        session.add(row)
        await session.flush()
        return _key_row_to_dto(row, raw_key=raw_key)


async def list_api_keys(user_id: str) -> list[ApiKeyDto]:
    db = DatabaseManager()
    async with db.session_scope() as session:
        stmt = (
            select(UserApiKey).where(UserApiKey.user_id == user_id).order_by(UserApiKey.created_at.desc())  # type: ignore[attr-defined]
        )
        rows = (await session.exec(stmt)).all()
    return [_key_row_to_dto(row) for row in rows]


async def delete_api_key(user_id: str, key_id: str) -> bool:
    db = DatabaseManager()
    async with db.session_scope() as session:
        stmt = select(UserApiKey).where(UserApiKey.id == key_id, UserApiKey.user_id == user_id)
        row = (await session.exec(stmt)).first()
        if row is None:
            return False
        await session.exec(
            delete(UserApiKey).where(
                UserApiKey.id == key_id,  # type: ignore[arg-type]
                UserApiKey.user_id == user_id,  # type: ignore[arg-type]
            )
        )
        return True


async def authenticate_api_key(raw_key: str) -> AuthUser | None:
    digest = hash_api_key(raw_key)
    db = DatabaseManager()
    async with db.session_scope() as session:
        key_row = (await session.exec(select(UserApiKey).where(UserApiKey.key_hash == digest))).first()
        if key_row is None:
            return None
        user_row = (await session.exec(select(UserAccount).where(UserAccount.id == key_row.user_id))).first()
        return _row_to_auth_user(user_row) if user_row is not None else None


def _parse_basic_auth(header_value: str) -> tuple[str, str] | None:
    scheme, _, encoded = header_value.partition(" ")
    if scheme.lower() != "basic" or not encoded.strip():
        return None
    try:
        decoded = base64.b64decode(encoded.strip(), validate=True).decode("utf-8")
    except (binascii.Error, UnicodeDecodeError):
        return None
    username, sep, password = decoded.partition(":")
    if not sep:
        return None
    return username.strip(), password


async def resolve_user_from_headers(api_key: str | None, authorization: str | None) -> AuthUser | None:
    static_key = Config.api_key
    auth_enabled = Config.auth_enabled
    if not auth_enabled and not static_key:
        return _default_user()

    if api_key:
        token = api_key.strip()
        if static_key and hmac.compare_digest(token, static_key):
            return _default_user()
        if auth_enabled:
            matched = await authenticate_api_key(token)
            if matched is not None:
                return matched

    if authorization:
        parsed = _parse_basic_auth(authorization)
        if parsed is not None:
            username, password = parsed
            if static_key and username == DEFAULT_USER_ID and hmac.compare_digest(password, static_key):
                return _default_user()
            if auth_enabled:
                matched = await authenticate_password(username, password)
                if matched is not None:
                    return matched
    return None


async def get_current_user(request: Request) -> AuthUser:
    user = await resolve_user_from_headers(
        request.headers.get("X-API-Key"),
        request.headers.get("Authorization"),
    )
    if user is None:
        raise HTTPException(
            status_code=401,
            detail="Authentication required",
            headers={"WWW-Authenticate": 'Basic realm="nhentai2komga"'},
        )
    return user


def get_current_user_id(user: Annotated[AuthUser, Depends(get_current_user)]) -> str:
    return user.id


def require_permission(permission: Permission) -> Callable[[AuthUser], AuthUser]:
    def _checker(user: Annotated[AuthUser, Depends(get_current_user)]) -> AuthUser:
        if not user.has_permission(permission):
            raise HTTPException(
                status_code=403,
                detail=f"Missing required permission: {permission.value}",
            )
        return user

    return _checker


def require_admin(user: Annotated[AuthUser, Depends(get_current_user)]) -> AuthUser:
    if not user.has_permission(Permission.ADMIN):
        raise HTTPException(status_code=403, detail="Admin privileges required")
    return user

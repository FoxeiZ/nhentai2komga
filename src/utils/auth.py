from __future__ import annotations

import base64
import binascii
import hmac
import json
from dataclasses import dataclass
from typing import TYPE_CHECKING, Annotated, Any, cast

from fastapi import Depends, HTTPException, Request

from ..config import Config
from .logger import get_logger

if TYPE_CHECKING:
    from .._types.komga import UserDto

logger = get_logger(__name__)

DEFAULT_USER_ID = "default"
_DEFAULT_ROLES = ["USER", "ADMIN"]


@dataclass(frozen=True, slots=True)
class AuthUser:
    id: str
    email: str
    password: str | None = None
    api_key: str | None = None
    roles: tuple[str, ...] = ("USER",)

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
        api_key=Config.api_key,
        roles=tuple(_DEFAULT_ROLES),
    )


def parse_configured_users() -> dict[str, AuthUser]:
    """parse optional AUTH_USERS JSON and single-user API_KEY into AuthUser records"""
    users: dict[str, AuthUser] = {}
    raw = Config.auth_users
    if raw and raw.strip():
        try:
            data: Any = json.loads(raw)
        except json.JSONDecodeError:
            logger.warning("invalid AUTH_USERS JSON; falling back to empty user map")
            data = {}
        if isinstance(data, dict):
            user_map = cast("dict[Any, Any]", data)
            for raw_id, spec in user_map.items():
                user_id = str(raw_id).strip()
                if not user_id:
                    continue
                if isinstance(spec, str) and spec:
                    users[user_id] = AuthUser(
                        id=user_id,
                        email=f"{user_id}@localhost",
                        password=spec,
                        api_key=spec,
                        roles=("USER",),
                    )
                elif isinstance(spec, dict):
                    spec_map = cast("dict[str, Any]", spec)
                    password_val = spec_map.get("password")
                    api_key_val = spec_map.get("api_key")
                    email_val = spec_map.get("email") or f"{user_id}@localhost"
                    roles_raw = spec_map.get("roles")
                    if isinstance(roles_raw, list) and roles_raw:
                        role_items = cast("list[Any]", roles_raw)
                        roles = tuple(str(r) for r in role_items if str(r).strip())
                    else:
                        roles = ("USER",)
                    users[user_id] = AuthUser(
                        id=user_id,
                        email=str(email_val),
                        password=str(password_val) if password_val else None,
                        api_key=str(api_key_val) if api_key_val else None,
                        roles=roles,
                    )

    if Config.api_key and DEFAULT_USER_ID not in users:
        users[DEFAULT_USER_ID] = AuthUser(
            id=DEFAULT_USER_ID,
            email=f"{DEFAULT_USER_ID}@localhost",
            password=Config.api_key,
            api_key=Config.api_key,
            roles=tuple(_DEFAULT_ROLES),
        )
    return users


def _match_api_key(token: str, users: dict[str, AuthUser]) -> AuthUser | None:
    for user in users.values():
        if user.api_key and hmac.compare_digest(token, user.api_key):
            return user
    return None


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


def _match_basic_auth(header_value: str, users: dict[str, AuthUser]) -> AuthUser | None:
    parsed = _parse_basic_auth(header_value)
    if parsed is None:
        return None
    username, password = parsed
    user = users.get(username)
    if user is None:
        # allow email login for Komga clients sending user@localhost
        for candidate in users.values():
            if candidate.email.lower() == username.lower():
                user = candidate
                break
    if user is None or not user.password:
        return None
    if hmac.compare_digest(password, user.password):
        return user
    return None


def resolve_user_from_headers(api_key: str | None, authorization: str | None) -> AuthUser | None:
    users = parse_configured_users()
    if not users:
        return _default_user()
    if api_key:
        matched = _match_api_key(api_key.strip(), users)
        if matched is not None:
            return matched
    if authorization:
        matched = _match_basic_auth(authorization, users)
        if matched is not None:
            return matched
    return None


def get_current_user(request: Request) -> AuthUser:
    user = resolve_user_from_headers(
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

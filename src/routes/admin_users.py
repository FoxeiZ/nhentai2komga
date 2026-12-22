from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Response

from .._types.komga import CreateUserRequestDto, ManagedUserDto, ResetPasswordRequestDto
from ..config import Config
from ..utils.auth import (
    AuthUser,
    create_user,
    delete_user,
    get_current_user,
    list_users,
    require_admin,
    update_password,
)

router = APIRouter(
    prefix="/admin",
    tags=["admin"],
)


@router.get("/auth-status")
async def get_auth_status(
    user: Annotated[AuthUser, Depends(get_current_user)],
) -> dict[str, object]:
    return {
        "authEnabled": Config.auth_enabled,
        "currentUser": user.to_dto(),
        "isAdmin": user.is_admin,
    }


@router.get("/users", response_model=list[ManagedUserDto])
async def admin_list_users(
    _admin: Annotated[AuthUser, Depends(require_admin)],
) -> list[ManagedUserDto]:
    return await list_users()


@router.post("/users", response_model=ManagedUserDto, status_code=201)
async def admin_create_user(
    body: CreateUserRequestDto,
    _admin: Annotated[AuthUser, Depends(require_admin)],
) -> ManagedUserDto:
    role_raw = (body.get("role") or "USER").strip().upper()
    if role_raw not in ("USER", "ADMIN"):
        raise HTTPException(status_code=400, detail="Role must be USER or ADMIN")
    roles: tuple[str, ...] = ("USER", "ADMIN") if role_raw == "ADMIN" else ("USER",)
    try:
        return await create_user(
            body["username"],
            body["password"],
            email=body.get("email") or None,
            roles=roles,
        )
    except ValueError as exc:
        msg = str(exc)
        status = 409 if "already exists" in msg else 400
        raise HTTPException(status_code=status, detail=msg) from exc


@router.delete("/users/{user_id}", status_code=204)
async def admin_delete_user(
    user_id: str,
    _admin: Annotated[AuthUser, Depends(require_admin)],
) -> Response:
    try:
        deleted = await delete_user(user_id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if not deleted:
        raise HTTPException(status_code=404, detail="User not found")
    return Response(status_code=204)


@router.post("/users/{user_id}/reset-password", status_code=204)
async def admin_reset_password(
    user_id: str,
    body: ResetPasswordRequestDto,
    _admin: Annotated[AuthUser, Depends(require_admin)],
) -> Response:
    try:
        updated = await update_password(user_id, body["newPassword"])
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if not updated:
        raise HTTPException(status_code=404, detail="User not found")
    return Response(status_code=204)

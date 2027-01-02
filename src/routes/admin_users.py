from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Response
from fastapi.responses import JSONResponse

from .._types.komga import (
    CreateUserRequestDto,
    ManagedUserDto,
    ResetPasswordRequestDto,
    UpdateUserRolesRequestDto,
)
from ..client.nhentai import NhentaiClientWithCache
from ..config import Config
from ..enums import Permission
from ..utils.auth import (
    AuthUser,
    create_user,
    delete_user,
    get_current_user,
    list_users,
    normalize_roles,
    require_admin,
    update_password,
    update_user_roles,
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
        "canDownload": user.has_permission(Permission.DOWNLOAD),
    }


@router.get("/health")
async def admin_health_check(
    _admin: Annotated[AuthUser, Depends(require_admin)],
) -> JSONResponse:
    nhentai_client = NhentaiClientWithCache()
    nhentai_ping = await nhentai_client.ping()
    if not nhentai_ping:
        return JSONResponse(status_code=503, content={"status": "error", "message": "nhentai API is unreachable"})
    try:
        await nhentai_client.get_cdn_config(fallback=False, bypass_cache=True)
    except Exception:
        return JSONResponse(
            status_code=503, content={"status": "error", "message": "Failed to retrieve CDN configuration"}
        )
    return JSONResponse(status_code=200, content={"status": "ok", "message": "Upstream service is healthy"})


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
    try:
        if "roles" in body:
            roles = normalize_roles(body["roles"])
        else:
            role_raw = (body.get("role") or "USER").strip().upper()
            if role_raw not in ("USER", "ADMIN"):
                raise HTTPException(status_code=400, detail="Role must be USER or ADMIN")
            roles = ("USER", "ADMIN") if role_raw == "ADMIN" else ("USER",)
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


@router.patch("/users/{user_id}/roles", response_model=ManagedUserDto)
async def admin_update_user_roles(
    user_id: str,
    body: UpdateUserRolesRequestDto,
    _admin: Annotated[AuthUser, Depends(require_admin)],
) -> ManagedUserDto:
    try:
        updated = await update_user_roles(user_id, body["roles"])
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if updated is None:
        raise HTTPException(status_code=404, detail="User not found")
    return updated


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

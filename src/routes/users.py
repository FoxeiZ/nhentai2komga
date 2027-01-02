from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query, Response

from .._types.auth import ChangePasswordRequestDto  # noqa: TC001
from .._types.komga import ApiKeyDto, ApiKeyRequestDto, UserDto
from ..config import Config
from ..utils.auth import (
    AuthUser,
    authenticate_password,
    create_api_key,
    delete_api_key,
    get_current_user,
    list_api_keys,
    update_password,
)

router = APIRouter(
    prefix="/users",
    tags=["users"],
)


@router.get("/me", response_model=UserDto)
async def get_me(
    user: Annotated[AuthUser, Depends(get_current_user)],
    remember_me: bool | None = Query(default=None, alias="remember-me"),
) -> UserDto:
    return user.to_dto()


@router.get("/me/api-keys", response_model=list[ApiKeyDto])
async def get_my_api_keys(
    user: Annotated[AuthUser, Depends(get_current_user)],
) -> list[ApiKeyDto]:
    return await list_api_keys(user.id)


@router.post("/me/api-keys", response_model=ApiKeyDto)
async def create_my_api_key(
    body: ApiKeyRequestDto,
    user: Annotated[AuthUser, Depends(get_current_user)],
) -> ApiKeyDto:
    try:
        return await create_api_key(user.id, body["comment"])
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except LookupError as exc:
        raise HTTPException(
            status_code=400,
            detail="Enable AUTH_ENABLED=true and sign in with a user account to manage API keys",
        ) from exc


@router.delete("/me/api-keys/{key_id}", status_code=204)
async def delete_my_api_key(
    key_id: str,
    user: Annotated[AuthUser, Depends(get_current_user)],
) -> Response:
    deleted = await delete_api_key(user.id, key_id)
    if not deleted:
        raise HTTPException(status_code=404, detail="API key not found")
    return Response(status_code=204)


@router.post("/me/password", status_code=204)
async def change_my_password(
    body: ChangePasswordRequestDto,
    user: Annotated[AuthUser, Depends(get_current_user)],
) -> Response:
    if not Config.auth_enabled:
        raise HTTPException(
            status_code=400,
            detail="Enable AUTH_ENABLED=true and sign in with a user account to change your password",
        )
    verified = await authenticate_password(user.id, body["currentPassword"])
    if verified is None:
        raise HTTPException(status_code=400, detail="Current password is incorrect")
    try:
        updated = await update_password(user.id, body["newPassword"])
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if not updated:
        raise HTTPException(status_code=404, detail="User not found")
    return Response(status_code=204)

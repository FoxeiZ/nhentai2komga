from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, Query

from .._types.komga import UserDto
from ..utils.auth import AuthUser, get_current_user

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

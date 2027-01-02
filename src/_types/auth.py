from typing import NotRequired, TypedDict


class ManagedUserDto(TypedDict):
    id: str
    email: str
    roles: list[str]
    createdAt: str
    updatedAt: str


class CreateUserRequestDto(TypedDict):
    username: str
    password: str
    email: NotRequired[str]
    role: NotRequired[str]
    roles: NotRequired[list[str]]


class UpdateUserRolesRequestDto(TypedDict):
    roles: list[str]


class ResetPasswordRequestDto(TypedDict):
    newPassword: str


class ChangePasswordRequestDto(TypedDict):
    currentPassword: str
    newPassword: str

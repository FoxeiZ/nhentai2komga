from sqlmodel import Field, SQLModel


class UserAccount(SQLModel, table=True):
    __tablename__ = "user_account"  # type: ignore

    id: str = Field(primary_key=True)
    email: str = Field(unique=True, index=True)
    password_hash: str
    salt: str
    roles: str = Field(default="USER")
    created_at: str
    updated_at: str


class UserApiKey(SQLModel, table=True):
    __tablename__ = "user_api_key"  # type: ignore

    id: str = Field(primary_key=True)
    user_id: str = Field(foreign_key="user_account.id", index=True)
    comment: str
    key_hash: str = Field(unique=True, index=True)
    key_preview: str
    created_at: str
    last_modified_at: str

import time

from sqlmodel import Field, SQLModel


class KeyValueData(SQLModel, table=True):
    __tablename__ = "_cache"  # type: ignore

    key: str = Field(primary_key=True)
    value: str = Field(default="")
    type: str = Field(default="generic")
    ttl: float | None = Field(default=None, nullable=True)
    created_at: float = Field(default_factory=time.time)


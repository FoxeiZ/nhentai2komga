import time

from sqlalchemy.orm import Mapped
from sqlmodel import Field, SQLModel


class KeyValueData(SQLModel, table=True):
    __tablename__ = "_cache"  # type: ignore

    key: Mapped[str] = Field(primary_key=True)
    value: Mapped[str] = Field(default="")
    type: Mapped[str] = Field(default="generic")
    ttl: Mapped[float | None] = Field(default=None, nullable=True)
    created_at: Mapped[float] = Field(default_factory=time.time)

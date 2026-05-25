import time
from typing import TYPE_CHECKING

from sqlalchemy import UniqueConstraint
from sqlmodel import Field, Relationship, SQLModel

from .links import SeriesTagLink

if TYPE_CHECKING:
    from .series import Series


class Tag(SQLModel, table=True):
    __tablename__ = "tag"  # type: ignore
    __table_args__ = (UniqueConstraint("type", "name", name="uq_tag_type_name"),)

    pk: int | None = Field(default=None, primary_key=True)
    id: int | None = Field(default=None, index=True)
    type: str = Field(index=True)
    name: str = Field(index=True)
    slug: str = Field(default="")
    url: str = Field(default="")
    count: int = Field(default=0)
    updated_at: float = Field(default_factory=time.time)

    # relationship to series parents via link table
    series: list["Series"] = Relationship(back_populates="tags", link_model=SeriesTagLink)

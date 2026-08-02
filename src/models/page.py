from typing import TYPE_CHECKING, Optional

from sqlalchemy.orm import Mapped
from sqlmodel import Field, Relationship, SQLModel

if TYPE_CHECKING:
    from .._types.nhentai import PageInfo
    from .series import Series


class Page(SQLModel, table=True):
    __tablename__ = "page"  # type: ignore

    id: Mapped[int | None] = Field(default=None, primary_key=True)
    series_id: Mapped[int] = Field(foreign_key="series.id", index=True)
    number: Mapped[int]
    path: Mapped[str]
    width: Mapped[int]
    height: Mapped[int]
    thumbnail: Mapped[str]
    thumbnail_width: Mapped[int]
    thumbnail_height: Mapped[int]

    series: Optional["Series"] = Relationship(back_populates="pages")

    @classmethod
    def from_json(cls, series_id: int, p: "PageInfo") -> "Page":
        return cls(
            series_id=series_id,
            number=p.get("number", 0),
            path=p.get("path", ""),
            width=p.get("width", 0),
            height=p.get("height", 0),
            thumbnail=p.get("thumbnail", ""),
            thumbnail_width=p.get("thumbnail_width", 0),
            thumbnail_height=p.get("thumbnail_height", 0),
        )

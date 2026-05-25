from typing import TYPE_CHECKING, Optional

from sqlmodel import Field, Relationship, SQLModel

if TYPE_CHECKING:
    from .._types.nhentai import PageInfo
    from .series import Series


class Page(SQLModel, table=True):
    __tablename__ = "page"  # type: ignore

    id: int | None = Field(default=None, primary_key=True)
    series_id: int = Field(foreign_key="series.id", index=True)
    number: int
    path: str
    width: int
    height: int
    thumbnail: str
    thumbnail_width: int
    thumbnail_height: int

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

from typing import TYPE_CHECKING, Optional

from sqlmodel import Field, Relationship, SQLModel

if TYPE_CHECKING:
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

    # relationship back to series parent
    series: Optional["Series"] = Relationship(back_populates="pages")

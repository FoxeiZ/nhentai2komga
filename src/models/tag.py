# pyright: reportAssignmentType=false

import time
from typing import TYPE_CHECKING

from sqlalchemy import UniqueConstraint
from sqlalchemy.orm import Mapped
from sqlmodel import Field, Relationship, SQLModel

from .links import (
    SeriesArtistLink,
    SeriesCategoryLink,
    SeriesCharacterLink,
    SeriesGroupLink,
    SeriesLanguageLink,
    SeriesParodyLink,
    SeriesTagLink,
)

if TYPE_CHECKING:
    from .._types.nhentai import TagResponse
    from .series import Series


class TagBase(SQLModel):
    pk: Mapped[int | None] = Field(default=None, primary_key=True)
    id: Mapped[int | None] = Field(default=None, index=True)
    name: Mapped[str] = Field(index=True)
    slug: Mapped[str] = Field(default="")
    url: Mapped[str] = Field(default="")
    count: Mapped[int] = Field(default=0)
    updated_at: Mapped[float] = Field(default_factory=time.time)

    def to_json(self) -> "TagResponse":
        return {
            "id": self.id or 0,
            "name": self.name,
            "slug": self.slug,
            "url": self.url,
            "count": self.count,
            "type": self.__tablename__.rstrip("s"),
        }


class Tag(TagBase, table=True):
    __tablename__ = "tag"
    __table_args__ = (UniqueConstraint("name", name="uq_tag_name"),)

    series: Mapped[list["Series"]] = Relationship(back_populates="tags", link_model=SeriesTagLink)


class Artist(TagBase, table=True):
    __tablename__ = "artist"
    __table_args__ = (UniqueConstraint("name", name="uq_artist_name"),)

    series: Mapped[list["Series"]] = Relationship(back_populates="artists", link_model=SeriesArtistLink)


class Parody(TagBase, table=True):
    __tablename__ = "parody"
    __table_args__ = (UniqueConstraint("name", name="uq_parody_name"),)

    series: Mapped[list["Series"]] = Relationship(back_populates="parodies", link_model=SeriesParodyLink)


class Character(TagBase, table=True):
    __tablename__ = "character"
    __table_args__ = (UniqueConstraint("name", name="uq_character_name"),)

    series: Mapped[list["Series"]] = Relationship(back_populates="characters", link_model=SeriesCharacterLink)


class Group(TagBase, table=True):
    __tablename__ = "group"
    __table_args__ = (UniqueConstraint("name", name="uq_group_name"),)

    series: Mapped[list["Series"]] = Relationship(back_populates="groups", link_model=SeriesGroupLink)


class Language(TagBase, table=True):
    __tablename__ = "language"
    __table_args__ = (UniqueConstraint("name", name="uq_language_name"),)

    series: Mapped[list["Series"]] = Relationship(back_populates="languages", link_model=SeriesLanguageLink)


class Category(TagBase, table=True):
    __tablename__ = "category"
    __table_args__ = (UniqueConstraint("name", name="uq_category_name"),)

    series: Mapped[list["Series"]] = Relationship(back_populates="categories", link_model=SeriesCategoryLink)

import time
from typing import TYPE_CHECKING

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
    from .page import Page
    from .tag import Artist, Category, Character, Group, Language, Parody, Tag


class Series(SQLModel, table=True):
    __tablename__ = "series"  # type: ignore

    id: int = Field(primary_key=True)
    media_id: str
    english_title: str
    japanese_title: str | None = Field(default=None)
    pretty_title: str | None = Field(default=None)
    cover_path: str
    cover_width: int
    cover_height: int
    thumbnail_path: str
    thumbnail_width: int
    thumbnail_height: int
    scanlator: str | None = Field(default=None)
    upload_date: int
    num_pages: int
    num_favorites: int
    created_at: float = Field(default_factory=time.time)
    updated_at: float = Field(default_factory=time.time)

    # relationships
    tags: list["Tag"] = Relationship(back_populates="series", link_model=SeriesTagLink)
    artists: list["Artist"] = Relationship(back_populates="series", link_model=SeriesArtistLink)
    parodies: list["Parody"] = Relationship(back_populates="series", link_model=SeriesParodyLink)
    characters: list["Character"] = Relationship(back_populates="series", link_model=SeriesCharacterLink)
    groups: list["Group"] = Relationship(back_populates="series", link_model=SeriesGroupLink)
    languages: list["Language"] = Relationship(back_populates="series", link_model=SeriesLanguageLink)
    categories: list["Category"] = Relationship(back_populates="series", link_model=SeriesCategoryLink)
    pages: list["Page"] = Relationship(
        back_populates="series", sa_relationship_kwargs={"cascade": "all, delete-orphan"}
    )

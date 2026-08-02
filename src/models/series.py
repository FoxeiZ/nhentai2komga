import time
from typing import TYPE_CHECKING, TypedDict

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
    from .._types.nhentai import GalleryDetailResponse
    from .page import Page
    from .tag import Artist, Category, Character, Group, Language, Parody, Tag


class DbObjsByRelation(TypedDict):
    tags: list["Tag"]
    artists: list["Artist"]
    parodies: list["Parody"]
    characters: list["Character"]
    groups: list["Group"]
    languages: list["Language"]
    categories: list["Category"]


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
    tags: Mapped[list["Tag"]] = Relationship(back_populates="series", link_model=SeriesTagLink)
    artists: Mapped[list["Artist"]] = Relationship(back_populates="series", link_model=SeriesArtistLink)
    parodies: Mapped[list["Parody"]] = Relationship(back_populates="series", link_model=SeriesParodyLink)
    characters: Mapped[list["Character"]] = Relationship(back_populates="series", link_model=SeriesCharacterLink)
    groups: Mapped[list["Group"]] = Relationship(back_populates="series", link_model=SeriesGroupLink)
    languages: Mapped[list["Language"]] = Relationship(back_populates="series", link_model=SeriesLanguageLink)
    categories: Mapped[list["Category"]] = Relationship(back_populates="series", link_model=SeriesCategoryLink)
    pages: Mapped[list["Page"]] = Relationship(
        back_populates="series", sa_relationship_kwargs={"cascade": "all, delete-orphan"}
    )

    def update_metadata(self, detail: "GalleryDetailResponse") -> None:
        title_dict = detail.get("title", {})
        cover_dict = detail.get("cover", {})
        thumb_dict = detail.get("thumbnail", {})

        self.media_id = detail.get("media_id", "")
        self.english_title = title_dict.get("english") or ""
        self.japanese_title = title_dict.get("japanese")
        self.pretty_title = title_dict.get("pretty")
        self.cover_path = cover_dict.get("path") or "cover.jpg"
        self.cover_width = cover_dict.get("width") or 0
        self.cover_height = cover_dict.get("height") or 0
        self.thumbnail_path = thumb_dict.get("path") or "thumb.jpg"
        self.thumbnail_width = thumb_dict.get("width") or 0
        self.thumbnail_height = thumb_dict.get("height") or 0
        self.scanlator = detail.get("scanlator") or ""
        self.upload_date = detail.get("upload_date", 0)
        self.num_pages = detail.get("num_pages", 0)
        self.num_favorites = detail.get("num_favorites", 0)
        self.updated_at = time.time()

    def update_relations(self, db_objs_by_relation: DbObjsByRelation) -> None:
        self.tags = db_objs_by_relation["tags"]
        self.artists = db_objs_by_relation["artists"]
        self.parodies = db_objs_by_relation["parodies"]
        self.characters = db_objs_by_relation["characters"]
        self.groups = db_objs_by_relation["groups"]
        self.languages = db_objs_by_relation["languages"]
        self.categories = db_objs_by_relation["categories"]

    @classmethod
    def from_json(cls, detail: "GalleryDetailResponse", db_objs_by_relation: DbObjsByRelation) -> "Series":
        title_dict = detail.get("title", {})
        cover_dict = detail.get("cover", {})
        thumb_dict = detail.get("thumbnail", {})

        return cls(
            id=detail["id"],
            media_id=detail.get("media_id", ""),
            english_title=title_dict.get("english") or "",
            japanese_title=title_dict.get("japanese"),
            pretty_title=title_dict.get("pretty"),
            cover_path=cover_dict.get("path") or "cover.jpg",
            cover_width=cover_dict.get("width") or 0,
            cover_height=cover_dict.get("height") or 0,
            thumbnail_path=thumb_dict.get("path") or "thumb.jpg",
            thumbnail_width=thumb_dict.get("width") or 0,
            thumbnail_height=thumb_dict.get("height") or 0,
            scanlator=detail.get("scanlator") or "",
            upload_date=detail.get("upload_date", 0),
            num_pages=detail.get("num_pages", 0),
            num_favorites=detail.get("num_favorites", 0),
            created_at=time.time(),
            updated_at=time.time(),
            tags=db_objs_by_relation["tags"],
            artists=db_objs_by_relation["artists"],
            parodies=db_objs_by_relation["parodies"],
            characters=db_objs_by_relation["characters"],
            groups=db_objs_by_relation["groups"],
            languages=db_objs_by_relation["languages"],
            categories=db_objs_by_relation["categories"],
        )

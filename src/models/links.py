# pyright: reportAssignmentType=false
from sqlalchemy.orm import Mapped
from sqlmodel import Field, SQLModel


class SeriesTagLink(SQLModel, table=True):
    __tablename__ = "series_tags"

    series_id: Mapped[int] = Field(foreign_key="series.id", primary_key=True)
    tag_id: Mapped[int] = Field(foreign_key="tag.pk", primary_key=True)


class SeriesArtistLink(SQLModel, table=True):
    __tablename__ = "series_artists"

    series_id: Mapped[int] = Field(foreign_key="series.id", primary_key=True)
    artist_id: Mapped[int] = Field(foreign_key="artist.pk", primary_key=True)


class SeriesParodyLink(SQLModel, table=True):
    __tablename__ = "series_parodies"

    series_id: Mapped[int] = Field(foreign_key="series.id", primary_key=True)
    parody_id: Mapped[int] = Field(foreign_key="parody.pk", primary_key=True)


class SeriesCharacterLink(SQLModel, table=True):
    __tablename__ = "series_characters"

    series_id: Mapped[int] = Field(foreign_key="series.id", primary_key=True)
    character_id: Mapped[int] = Field(foreign_key="character.pk", primary_key=True)


class SeriesGroupLink(SQLModel, table=True):
    __tablename__ = "series_groups"

    series_id: Mapped[int] = Field(foreign_key="series.id", primary_key=True)
    group_id: Mapped[int] = Field(foreign_key="group.pk", primary_key=True)


class SeriesLanguageLink(SQLModel, table=True):
    __tablename__ = "series_languages"

    series_id: Mapped[int] = Field(foreign_key="series.id", primary_key=True)
    language_id: Mapped[int] = Field(foreign_key="language.pk", primary_key=True)


class SeriesCategoryLink(SQLModel, table=True):
    __tablename__ = "series_categories"

    series_id: Mapped[int] = Field(foreign_key="series.id", primary_key=True)
    category_id: Mapped[int] = Field(foreign_key="category.pk", primary_key=True)

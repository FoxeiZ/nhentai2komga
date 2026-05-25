from sqlmodel import Field, SQLModel


class SeriesTagLink(SQLModel, table=True):
    __tablename__ = "series_tags"  # type: ignore

    series_id: int = Field(foreign_key="series.id", primary_key=True)
    tag_id: int = Field(foreign_key="tag.pk", primary_key=True)

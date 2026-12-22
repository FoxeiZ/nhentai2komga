from sqlmodel import Field, SQLModel


class ReadList(SQLModel, table=True):
    __tablename__ = "readlist"  # type: ignore

    id: str = Field(primary_key=True)
    user_id: str = Field(default="default", index=True)
    name: str = Field(index=True)
    summary: str = Field(default="")
    ordered: bool = Field(default=True)
    filtered: bool = Field(default=False)
    created_date: str
    last_modified_date: str


class ReadListItem(SQLModel, table=True):
    __tablename__ = "readlist_item"  # type: ignore

    readlist_id: str = Field(primary_key=True, foreign_key="readlist.id")
    book_id: str = Field(primary_key=True)
    position: int = Field(default=0, index=True)

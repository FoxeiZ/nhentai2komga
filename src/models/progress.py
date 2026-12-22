from sqlmodel import Field, SQLModel


class BookReadProgress(SQLModel, table=True):
    __tablename__ = "book_read_progress"  # type: ignore

    user_id: str = Field(default="default", primary_key=True)
    book_id: str = Field(primary_key=True)
    page: int = Field(default=1)
    completed: bool = Field(default=False)
    device_id: str = Field(default="nhentai2komga")
    device_name: str = Field(default="nhentai2komga")
    read_date: str
    created: str
    last_modified: str

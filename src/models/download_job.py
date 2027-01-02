import time

from sqlmodel import Field, SQLModel


class DownloadJob(SQLModel, table=True):
    __tablename__ = "download_job"  # type: ignore

    gallery_id: int = Field(primary_key=True)
    title: str = Field(default="")
    status: str = Field(index=True)
    active: bool = Field(default=False, index=True)
    total_images: int = Field(default=0)
    downloaded_images: int = Field(default=0)
    failed_images: int = Field(default=0)
    error: str | None = Field(default=None)
    payload_json: str | None = Field(default=None)
    started_at: float | None = Field(default=None)
    finished_at: float | None = Field(default=None)
    updated_at: float = Field(default_factory=time.time, index=True)
    bytes_downloaded: int = Field(default=0)
    retry_count: int = Field(default=0)
    failover_count: int = Field(default=0)
    rate_limit_hits: int = Field(default=0)
    stale_refresh_attempts: int = Field(default=0)

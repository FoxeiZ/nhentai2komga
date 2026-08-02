from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.responses import RedirectResponse

from .__about__ import __version__
from .db import DatabaseManager
from .routes import include_all_routes
from .utils.logger import configure_uvicorn_logging


@asynccontextmanager
async def lifespan(app: FastAPI):
    configure_uvicorn_logging()
    db = DatabaseManager()
    await db.ensure_initialized()
    yield
    await db.close()


app = FastAPI(lifespan=lifespan, title="nhentai2komga", version=__version__)


@app.get("/series/{series_id}", response_class=RedirectResponse)
async def get_series(series_id: str):
    return f"/api/v1/series/{series_id}/html"


include_all_routes(app)

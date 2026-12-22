from __future__ import annotations

import json
from base64 import b64encode
from contextlib import asynccontextmanager
from typing import Annotated

from fastapi import Depends, FastAPI
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse

from .__about__ import __version__
from .client.nhentai import NhentaiClient, NhentaiClientWithCache
from .db import DatabaseManager
from .downloader import DownloadPool
from .manga import AutoDiscard
from .routes import include_all_routes
from .routes.admin_page import render_admin_page
from .utils.auth import AuthUser, ensure_bootstrap_admin, get_current_user
from .utils.logger import configure_uvicorn_logging
from .utils.maintenance import MaintenanceScheduler


@asynccontextmanager
async def lifespan(app: FastAPI):
    configure_uvicorn_logging()
    db = DatabaseManager()
    await db.ensure_initialized()
    await ensure_bootstrap_admin()
    scheduler = MaintenanceScheduler()
    scheduler.start()
    try:
        yield
    finally:
        await scheduler.stop()
        await DownloadPool().shutdown(wait=True)
        await AutoDiscard.shutdown_all()
        await NhentaiClient.close_all()
        await db.close()


app = FastAPI(lifespan=lifespan, title="nhentai2komga", version=__version__)
app.add_middleware(GZipMiddleware, minimum_size=500, compresslevel=6)


@app.get("/health")
async def health_check() -> JSONResponse:
    nhentai_client = NhentaiClientWithCache()
    nhentai_ping = await nhentai_client.ping()
    if not nhentai_ping:
        return JSONResponse(status_code=503, content={"status": "error", "message": "nhentai API is unreachable"})
    try:
        await nhentai_client.get_cdn_config(fallback=False, bypass_cache=True)
    except Exception:
        return JSONResponse(
            status_code=503, content={"status": "error", "message": "Failed to retrieve CDN configuration"}
        )
    return JSONResponse(status_code=200, content={"status": "ok", "message": "Service is healthy"})


@app.get("/")
@app.get("/generate-api-key")
async def generate_api_key():
    """demo stub returning a fixed base64-encoded user context payload; filtering is not enabled"""
    user_info = {
        "user": "example_user",
        "blocked": ["tag1", "tag2"],
        "allowed": ["tag3", "tag4"],
    }
    user_json = json.dumps(user_info)
    api_key = b64encode(user_json.encode("utf-8")).decode("utf-8")
    return {
        "stub": True,
        "note": "Demo stub; X-API-Key user context filtering is not implemented.",
        "api_key": api_key,
        "original_data": user_info,
    }


@app.get("/series/{series_id}", response_class=RedirectResponse)
async def get_series(series_id: str):
    return f"/api/v1/series/{series_id}/html"


@app.get("/admin", response_class=HTMLResponse)
async def get_admin_page(_user: Annotated[AuthUser, Depends(get_current_user)]) -> HTMLResponse:
    return HTMLResponse(content=render_admin_page())


include_all_routes(app)

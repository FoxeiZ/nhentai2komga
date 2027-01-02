from __future__ import annotations

from contextlib import asynccontextmanager
from typing import Annotated

from fastapi import Depends, FastAPI
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse

from .__about__ import __version__
from .client.nhentai import NhentaiClient
from .db import DatabaseManager
from .downloader import DownloadPool
from .manga import AutoDiscard
from .routes import include_all_routes
from .routes.admin_page import render_admin_page
from .utils.auth import AuthUser, ensure_bootstrap_admin, get_current_user
from .utils.komga_link import KomgaLinkResolver
from .utils.logger import configure_uvicorn_logging
from .utils.maintenance import MaintenanceScheduler


@asynccontextmanager
async def lifespan(app: FastAPI):
    configure_uvicorn_logging()
    db = DatabaseManager()
    await db.ensure_initialized()
    await DownloadPool().restore_from_db()
    await ensure_bootstrap_admin()
    scheduler = MaintenanceScheduler()
    scheduler.start()
    try:
        yield
    finally:
        await scheduler.stop()
        await DownloadPool().shutdown(wait=True)
        await AutoDiscard.shutdown_all()
        await KomgaLinkResolver.close_all()
        await NhentaiClient.close_all()
        await db.close()


app = FastAPI(lifespan=lifespan, title="nhentai2komga", version=__version__)
app.add_middleware(GZipMiddleware, minimum_size=500, compresslevel=6)


@app.get("/health")
async def health_check() -> JSONResponse:
    return JSONResponse(status_code=200, content={"status": "ok", "message": "Service is healthy"})


@app.get("/")
async def root_status() -> JSONResponse:
    return JSONResponse(status_code=200, content={"service": "nhentai2komga", "status": "ok"})


@app.get("/series/{series_id}", response_class=RedirectResponse)
async def get_series(series_id: str):
    return f"/api/v1/series/{series_id}/html"


@app.get("/admin", response_class=HTMLResponse)
async def get_admin_page(_user: Annotated[AuthUser, Depends(get_current_user)]) -> HTMLResponse:
    return HTMLResponse(content=render_admin_page())


@app.api_route("/admin/logout", methods=["GET", "POST"], response_class=HTMLResponse)
async def logout_admin_page() -> HTMLResponse:
    return HTMLResponse(
        content='<!DOCTYPE html><html lang="en"><meta charset="utf-8"><title>Signed out</title>'
        '<body><p>Signed out.</p><p><a href="/admin">Sign in again</a></p></body></html>',
        status_code=401,
        headers={
            "WWW-Authenticate": 'Basic realm="nhentai2komga"',
            "Cache-Control": "no-store",
        },
    )


include_all_routes(app)

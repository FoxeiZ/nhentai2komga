from fastapi import FastAPI

from .libraries import router as libraries_router


def include_all_routes(app: FastAPI):
    app.include_router(libraries_router)


__all__ = [
    "include_all_routes",
    "libraries_router",
]

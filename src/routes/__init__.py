from fastapi import Depends, FastAPI

from ..enums import Permission
from ..utils.auth import get_current_user, require_permission
from .admin_users import router as admin_users_router
from .authors import router as authors_router
from .books import router as books_router
from .collections import router as collections_router
from .downloads import router as downloads_router
from .genres import router as genres_router
from .libraries import router as libraries_router
from .maintenance import router as maintenance_router
from .publishers import router as publishers_router
from .readlists import router as readlists_router
from .series import router as series_router
from .series_v2 import router as series_v2_router
from .tags import router as tags_router
from .users import router as users_router


def include_all_routes(app: FastAPI, prefix: str = "/api/v1") -> None:
    auth_deps = [Depends(get_current_user)]
    read_deps = [Depends(require_permission(Permission.READ))]
    app.include_router(admin_users_router, prefix=prefix, dependencies=auth_deps)
    app.include_router(maintenance_router, prefix=prefix, dependencies=auth_deps)
    app.include_router(libraries_router, prefix=prefix, dependencies=read_deps)
    app.include_router(series_router, prefix=prefix, dependencies=read_deps)
    app.include_router(books_router, prefix=prefix, dependencies=read_deps)
    app.include_router(authors_router, prefix=prefix, dependencies=read_deps)
    app.include_router(collections_router, prefix=prefix, dependencies=read_deps)
    app.include_router(downloads_router, prefix=prefix, dependencies=read_deps)
    app.include_router(genres_router, prefix=prefix, dependencies=read_deps)
    app.include_router(publishers_router, prefix=prefix, dependencies=read_deps)
    app.include_router(readlists_router, prefix=prefix, dependencies=read_deps)
    app.include_router(tags_router, prefix=prefix, dependencies=read_deps)
    app.include_router(series_v2_router, prefix="/api/v2", dependencies=read_deps)
    app.include_router(users_router, prefix="/api/v2", dependencies=auth_deps)


__all__ = [
    "include_all_routes",
]

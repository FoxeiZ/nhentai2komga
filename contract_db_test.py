from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import shutil
import tempfile
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent
OPENAPI_SPEC_PATH = REPO_ROOT / "komga-openapi.json"
SOURCE_DB_PATH = REPO_ROOT / "galleries" / "nhentai2komga.db"

_ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_ISO_DATETIME_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})$")


def _file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _copy_sqlite_db(src_db: Path, dst_dir: Path) -> Path:
    dst_db = dst_dir / src_db.name
    shutil.copy2(src_db, dst_db)
    for suffix in ("-wal", "-shm"):
        sidecar = src_db.with_name(src_db.name + suffix)
        if sidecar.exists():
            shutil.copy2(sidecar, dst_dir / sidecar.name)
    return dst_db


def _resolve_ref(spec: dict[str, Any], ref: str) -> dict[str, Any]:
    if not ref.startswith("#/"):
        raise ValueError(f"unsupported OpenAPI ref: {ref}")
    node: Any = spec
    for part in ref[2:].split("/"):
        node = node[part]
    if not isinstance(node, dict):
        raise TypeError(f"resolved ref is not an object: {ref}")
    return node


def _matches_type(value: Any, schema_type: str, schema_format: str | None) -> bool:
    checks = {
        "null": value is None,
        "boolean": isinstance(value, bool),
        "integer": isinstance(value, int) and not isinstance(value, bool),
        "number": isinstance(value, (int, float)) and not isinstance(value, bool),
        "array": isinstance(value, list),
        "object": isinstance(value, dict),
    }
    if schema_type in checks:
        return checks[schema_type]
    if schema_type != "string" or not isinstance(value, str):
        return False
    if schema_format == "date":
        return bool(_ISO_DATE_RE.match(value))
    if schema_format == "date-time":
        return bool(_ISO_DATETIME_RE.match(value))
    return True


def validate_schema(
    spec: dict[str, Any],
    value: Any,
    schema: dict[str, Any],
    path: str = "$",
) -> list[str]:
    """validate a JSON value against an OpenAPI 3.1 schema fragment"""
    if "$ref" in schema:
        return validate_schema(spec, value, _resolve_ref(spec, schema["$ref"]), path)

    errors: list[str] = []

    if "allOf" in schema:
        for idx, sub in enumerate(schema["allOf"]):
            errors.extend(validate_schema(spec, value, sub, f"{path}<allOf[{idx}]>"))
        return errors

    if "anyOf" in schema:
        if not any(not validate_schema(spec, value, sub, path) for sub in schema["anyOf"]):
            errors.append(f"{path}: value did not match anyOf schema")
        return errors

    if "oneOf" in schema:
        matches = sum(1 for sub in schema["oneOf"] if not validate_schema(spec, value, sub, path))
        if matches != 1:
            errors.append(f"{path}: value matched {matches} oneOf schemas (expected 1)")
        return errors

    if schema.get("nullable") and value is None:
        return errors

    schema_type = schema.get("type")
    schema_format = schema.get("format")
    if isinstance(schema_type, list):
        if not any(_matches_type(value, t, schema_format) for t in schema_type):
            errors.append(f"{path}: expected one of {schema_type}, got {type(value).__name__}")
            return errors
    elif isinstance(schema_type, str) and not _matches_type(value, schema_type, schema_format):
        errors.append(f"{path}: expected {schema_type} (format={schema_format}), got {type(value).__name__}")
        return errors

    if "enum" in schema and value not in schema["enum"]:
        errors.append(f"{path}: value {value!r} not in enum {schema['enum']!r}")

    if isinstance(value, list) and "items" in schema:
        for idx, item in enumerate(value):
            errors.extend(validate_schema(spec, item, schema["items"], f"{path}[{idx}]"))

    if isinstance(value, dict):
        required = schema.get("required", [])
        errors.extend(f"{path}: missing required field '{key}'" for key in required if key not in value)

        properties = schema.get("properties", {})
        for key, prop_schema in properties.items():
            if key in value:
                errors.extend(validate_schema(spec, value[key], prop_schema, f"{path}.{key}"))

        additional = schema.get("additionalProperties", True)
        if additional is False:
            unknown = set(value) - set(properties)
            errors.extend(f"{path}: unexpected additional property '{key}'" for key in sorted(unknown))
        elif isinstance(additional, dict):
            for key, item_val in value.items():
                if key not in properties:
                    errors.extend(validate_schema(spec, item_val, additional, f"{path}.{key}"))

    return errors


def _get_response_schema(
    spec: dict[str, Any], route_path: str, method: str = "get", status: str = "200"
) -> dict[str, Any]:
    operation = spec["paths"][route_path][method]
    content = operation["responses"][status]["content"]
    media = content.get("application/json") or next(iter(content.values()))
    return media["schema"]


def _inspect_copied_db(db_module: Any) -> dict[str, Any]:
    # deferred until GALLERY_PATH points to the isolated DB copy
    from sqlmodel import func, select  # noqa: PLC0415

    from src.models.series import Series  # noqa: PLC0415
    from src.models.tag import Artist, Category, Group, Language, Tag  # noqa: PLC0415

    async def _query() -> dict[str, Any]:
        db = db_module.DatabaseManager()
        await db.ensure_initialized()
        counts: dict[str, int] = {}
        first_series_id: int | None = None
        async with db.session_scope(commit=False) as session:
            for name, model in (
                ("series", Series),
                ("category", Category),
                ("group", Group),
                ("language", Language),
                ("artist", Artist),
                ("tag", Tag),
            ):
                res = await session.exec(select(func.count()).select_from(model))
                counts[name] = int(res.one())
            if counts["series"] > 0:
                res = await session.exec(select(Series.id).order_by(Series.id).limit(1))
                first_series_id = res.first()
        return {"counts": counts, "first_series_id": first_series_id}

    return asyncio.run(_query())


def _build_list_item_from_detail(detail: dict[str, Any]) -> dict[str, Any]:
    title = detail.get("title", {})
    thumb = detail.get("thumbnail", {})
    tag_ids = [t["id"] for t in detail.get("tags", []) if isinstance(t, dict) and isinstance(t.get("id"), int)]
    return {
        "id": detail["id"],
        "media_id": detail.get("media_id", str(detail["id"])),
        "english_title": title.get("english") or title.get("pretty") or "",
        "japanese_title": title.get("japanese") or "",
        "thumbnail": thumb.get("path") or "",
        "thumbnail_width": thumb.get("width") or 0,
        "thumbnail_height": thumb.get("height") or 0,
        "tag_ids": tag_ids,
        "num_pages": detail.get("num_pages", 0),
        "blacklisted": False,
    }


def _synthetic_detail() -> dict[str, Any]:
    return {
        "id": 900001,
        "media_id": "900001",
        "title": {
            "english": "[Group] Synthetic Contract Sample",
            "japanese": "Synthetic",
            "pretty": "Synthetic Contract Sample",
        },
        "cover": {"path": "galleries/900001/cover.jpg", "width": 350, "height": 500},
        "thumbnail": {"path": "galleries/900001/thumb.jpg", "width": 250, "height": 357},
        "scanlator": "sample",
        "upload_date": 1700000000,
        "tags": [
            {"id": 12227, "type": "language", "name": "english", "url": "", "count": 1000},
            {"id": 33172, "type": "category", "name": "manga", "url": "", "count": 1000},
            {"id": 1, "type": "artist", "name": "sample-artist", "url": "", "count": 500},
            {"id": 2, "type": "group", "name": "sample-group", "url": "", "count": 500},
            {"id": 3, "type": "tag", "name": "sample-tag", "url": "", "count": 500},
        ],
        "num_pages": 2,
        "num_favorites": 1,
        "pages": [
            {"number": 1, "path": "galleries/900001/1.jpg", "width": 800, "height": 1200},
            {"number": 2, "path": "galleries/900001/2.png", "width": 800, "height": 1200},
        ],
    }


def main() -> int:
    spec = json.loads(OPENAPI_SPEC_PATH.read_text(encoding="utf-8"))
    temp_dir = Path(tempfile.mkdtemp(prefix="nhentai2komga-contract-db-"))
    source_exists = SOURCE_DB_PATH.exists()
    source_sha_before = _file_sha256(SOURCE_DB_PATH) if source_exists else None

    try:
        if source_exists:
            _copy_sqlite_db(SOURCE_DB_PATH, temp_dir)
            print(f"DB_COPY=READY source_bytes={SOURCE_DB_PATH.stat().st_size}")
        else:
            print("DB_COPY=SKIPPED (galleries/nhentai2komga.db not found; using synthetic fixtures)")

        os.environ["GALLERY_PATH"] = str(temp_dir)

        from fastapi.testclient import TestClient  # noqa: PLC0415

        import src.db as db_module  # noqa: PLC0415
        from src.app import app  # noqa: PLC0415
        from src.client.nhentai import NhentaiClient, NhentaiClientWithCache  # noqa: PLC0415
        from src.utils.cache import MetadataCacheManager  # noqa: PLC0415

        # inspect real copied database before any route calls
        db_info = _inspect_copied_db(db_module)
        counts = db_info["counts"]
        print(f"DB_ROW_COUNTS={counts}")
        assert db_module.DatabaseManager()._filepath.startswith(str(temp_dir)), (
            "DatabaseManager must point to the temporary DB copy"
        )

        # verify MetadataCacheManager reads cleanly on real copied rows
        async def _read_caches() -> tuple[dict[int, str], dict[str, Any] | None]:
            cache = MetadataCacheManager()
            lang_map = await cache.get_language_tag_map()
            sample_detail: dict[str, Any] | None = None
            if db_info["first_series_id"] is not None:
                raw = await cache.get_series(int(db_info["first_series_id"]), check_ttl=False)
                if raw is not None:
                    sample_detail = dict(raw)
            return lang_map, sample_detail

        lang_map, sample_detail = asyncio.run(_read_caches())
        print(f"CACHE_READ language_map={len(lang_map)} sample_series_loaded={sample_detail is not None}")

        active_detail = sample_detail if sample_detail is not None else _synthetic_detail()
        sample_series_id = str(active_detail["id"])
        sample_list_item = _build_list_item_from_detail(active_detail)

        # prevent any accidental outbound network calls while validating contract shapes
        orig_get_homepage_paginated = NhentaiClientWithCache.get_homepage_paginated
        orig_search_paginated = NhentaiClientWithCache.search_paginated
        orig_get_gallery = NhentaiClientWithCache.get_gallery
        orig_get_all_tags = NhentaiClient.get_tags_by_type
        orig_super_get_gallery = NhentaiClient.get_gallery

        async def _mock_homepage_paginated(self: NhentaiClientWithCache, page: int = 1) -> dict[str, Any]:
            return {
                "result": [sample_list_item],
                "num_pages": 1,
                "per_page": 25,
                "total": 1,
            }

        async def _mock_search_paginated(
            self: NhentaiClientWithCache, query: str, sort: str = "date", page: int = 1
        ) -> dict[str, Any]:
            return {
                "result": [sample_list_item],
                "num_pages": 1,
                "per_page": 25,
                "total": 1,
            }

        async def _mock_get_gallery(self: NhentaiClientWithCache, gallery_id: int) -> dict[str, Any] | None:
            if str(gallery_id) == sample_series_id:
                return active_detail
            return None

        async def _mock_super_get_gallery(self: NhentaiClient, gallery_id: int) -> dict[str, Any] | None:
            raise AssertionError(f"unexpected outbound network fetch for gallery {gallery_id}")

        async def _mock_get_tags_by_type(
            self: NhentaiClient,
            tag_type: str,
            page: int = 1,
            per_page: int = 100,
            sort: Any = "popular",
        ) -> dict[str, Any]:
            return {
                "result": [
                    {"id": 1, "type": tag_type, "name": f"sample-{tag_type}", "url": "", "count": 500},
                ],
                "num_pages": 1,
                "per_page": per_page,
                "total": 1,
            }

        NhentaiClientWithCache.get_homepage_paginated = _mock_homepage_paginated  # type: ignore[method-assign]
        NhentaiClientWithCache.search_paginated = _mock_search_paginated  # type: ignore[method-assign]
        NhentaiClientWithCache.get_gallery = _mock_get_gallery  # type: ignore[method-assign]
        NhentaiClient.get_gallery = _mock_super_get_gallery  # type: ignore[method-assign]
        NhentaiClient.get_tags_by_type = _mock_get_tags_by_type  # type: ignore[method-assign]

        # disable background tag worker during deterministic contract run
        os.environ["BACKGROUND_TAG_FETCH_ENABLED"] = "false"

        checks: list[tuple[str, str, int, dict[str, Any]]] = [
            ("/api/v1/libraries", "/api/v1/libraries", 200, _get_response_schema(spec, "/api/v1/libraries")),
            (
                "/api/v1/libraries/lang-english",
                "/api/v1/libraries/{libraryId}",
                200,
                _get_response_schema(spec, "/api/v1/libraries/{libraryId}"),
            ),
            ("/api/v1/series", "/api/v1/series", 200, _get_response_schema(spec, "/api/v1/series")),
            (
                f"/api/v1/series/{sample_series_id}",
                "/api/v1/series/{seriesId}",
                200,
                _get_response_schema(spec, "/api/v1/series/{seriesId}"),
            ),
            (
                f"/api/v1/series/{sample_series_id}/books?unpaged=false",
                "/api/v1/series/{seriesId}/books",
                200,
                _get_response_schema(spec, "/api/v1/series/{seriesId}/books"),
            ),
            (
                f"/api/v1/series/{sample_series_id}/books?unpaged=true",
                "/api/v1/series/{seriesId}/books",
                200,
                _get_response_schema(spec, "/api/v1/series/{seriesId}/books"),
            ),
            (
                f"/api/v1/books/{sample_series_id}/pages",
                "/api/v1/books/{bookId}/pages",
                200,
                _get_response_schema(spec, "/api/v1/books/{bookId}/pages"),
            ),
            ("/api/v1/collections", "/api/v1/collections", 200, _get_response_schema(spec, "/api/v1/collections")),
            ("/api/v1/authors", "/api/v1/authors", 200, _get_response_schema(spec, "/api/v1/authors")),
            (
                "/api/v1/authors/names",
                "/api/v1/authors/names",
                200,
                _get_response_schema(spec, "/api/v1/authors/names"),
            ),
            (
                "/api/v1/authors/roles",
                "/api/v1/authors/roles",
                200,
                _get_response_schema(spec, "/api/v1/authors/roles"),
            ),
            ("/api/v1/genres", "/api/v1/genres", 200, _get_response_schema(spec, "/api/v1/genres")),
            ("/api/v1/publishers", "/api/v1/publishers", 200, _get_response_schema(spec, "/api/v1/publishers")),
            ("/api/v1/tags", "/api/v1/tags", 200, _get_response_schema(spec, "/api/v1/tags")),
            ("/api/v1/tags/series", "/api/v1/tags/series", 200, _get_response_schema(spec, "/api/v1/tags/series")),
            (
                f"/api/v1/tags/book?series_id={sample_series_id}",
                "/api/v1/tags/book",
                200,
                _get_response_schema(spec, "/api/v1/tags/book"),
            ),
        ]

        all_errors: dict[str, list[str]] = {}
        try:
            with TestClient(app) as test_client:
                # verify canonical no-slash routes return directly with no 307 redirect
                no_slash_series = test_client.get("/api/v1/series?page=0", follow_redirects=False)
                print(
                    f"SLASH_CHECK /api/v1/series?page=0 status={no_slash_series.status_code} "
                    f"location={no_slash_series.headers.get('location')}"
                )
                assert no_slash_series.status_code == 200, (
                    f"expected direct 200 without redirect, got {no_slash_series.status_code}"
                )

                for req_path, spec_path, expected_status, schema in checks:
                    display_path = req_path.replace(sample_series_id, "<sample_id>")
                    resp = test_client.get(req_path, follow_redirects=False)
                    if resp.status_code != expected_status:
                        all_errors[display_path] = [f"expected HTTP {expected_status}, got {resp.status_code}"]
                        continue
                    payload = resp.json()
                    errors = validate_schema(spec, payload, schema)
                    if errors:
                        all_errors[f"{display_path} ({spec_path})"] = errors
                        print(f"CONTRACT_FAIL {display_path} errors={len(errors)}")
                    else:
                        print(f"CONTRACT_PASS {display_path}")
        finally:
            NhentaiClientWithCache.get_homepage_paginated = orig_get_homepage_paginated  # type: ignore[method-assign]
            NhentaiClientWithCache.search_paginated = orig_search_paginated  # type: ignore[method-assign]
            NhentaiClientWithCache.get_gallery = orig_get_gallery  # type: ignore[method-assign]
            NhentaiClient.get_gallery = orig_super_get_gallery  # type: ignore[method-assign]
            NhentaiClient.get_tags_by_type = orig_get_all_tags  # type: ignore[method-assign]

        if source_exists:
            source_sha_after = _file_sha256(SOURCE_DB_PATH)
            assert source_sha_before == source_sha_after, "original galleries/nhentai2komga.db was modified!"
            print("ORIGINAL_DB_UNCHANGED=True")

        if all_errors:
            print("\nCONTRACT_VALIDATION_ERRORS:")
            for endpoint, errs in all_errors.items():
                print(f"- {endpoint}:")
                for err in errs[:10]:
                    print(f"  - {err}")
                if len(errs) > 10:
                    print(f"  - ... ({len(errs) - 10} more)")
            return 1

        print("\nAll existing-DB and Komga OpenAPI contract checks passed!")
        return 0
    finally:
        shutil.rmtree(temp_dir, ignore_errors=True)
        print(f"TEMP_DIR_EXISTS_AFTER={temp_dir.exists()}")


if __name__ == "__main__":
    raise SystemExit(main())

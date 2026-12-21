# pyright: reportPrivateUsage=false
from __future__ import annotations

import gc
import logging
from pathlib import Path
from typing import TYPE_CHECKING
from unittest.mock import patch

import src.app as app_module
import src.config as config_module
from src.client.nhentai import DoHAsyncTransport, NhentaiClient, NhentaiClientWithCache
from src.db import DatabaseManager
from src.downloader import DownloadPool
from src.enums import FileStatus
from src.manga import AutoDiscard, CbzPage
from src.utils import cache as cache_module
from src.utils.cache import MetadataCacheManager
from src.utils.xml import XMLIOWriter, XMLReader

if TYPE_CHECKING:
    from fastapi.testclient import TestClient


async def test_dead01_02_03_04_cleanup(client: TestClient) -> None:
    assert not Path("src/extensions.py").exists()
    assert not hasattr(config_module, "ONION_BASE_URL")
    assert not hasattr(DownloadPool, "_update_progress_and_task")
    assert not hasattr(DownloadPool, "get_paginate_progress")
    assert not hasattr(DownloadPool, "is_downloading")
    assert not hasattr(DatabaseManager, "get_sync_session")
    assert not hasattr(DatabaseManager, "session_scope_sync")
    assert not hasattr(XMLReader, "parse_file")
    assert not hasattr(XMLReader, "dump")
    assert not hasattr(XMLIOWriter, "save")
    assert not hasattr(FileStatus, "PLACEHOLDER")
    for removed in ("extract_top_level_domain", "generate_cache_keys", "CacheEntry", "ThumbnailCache"):
        assert not hasattr(cache_module, removed), f"{removed} should be removed from src.utils.cache"
    for removed in ("add_genres", "add_publishers", "set_genres", "set_publishers"):
        assert not hasattr(MetadataCacheManager, removed), f"{removed} should be removed from MetadataCacheManager"

    assert not hasattr(app_module, "user_ctx")
    assert not hasattr(app_module, "context_middleware")
    for path in ("/", "/generate-api-key"):
        resp = client.get(path)
        assert resp.status_code == 200
        body = resp.json()
        assert body["stub"] is True
        assert "note" in body
        assert "api_key" in body
        assert "original_data" in body

    assert "__del__" not in CbzPage.__dict__

    warnings_seen: list[str] = []

    class _Capture(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            if record.levelno >= logging.WARNING:
                warnings_seen.append(record.getMessage())

    handler = _Capture()
    ad_logger = logging.getLogger("AutoDiscard")
    ad_logger.addHandler(handler)
    try:
        dummy = type("DummyGC", (), {"_pages": [1]})()
        inst = AutoDiscard(dummy, "_pages", threshold=600)
        await AutoDiscard.shutdown_all()
        del inst
        gc.collect()
    finally:
        ad_logger.removeHandler(handler)
    assert not warnings_seen, f"unexpected AutoDiscard warnings: {warnings_seen}"


async def test_dl06_graceful_shutdown() -> None:
    nhentai_client = NhentaiClient.__new__(NhentaiClient)
    nhentai_client.__init__()
    cached_client = NhentaiClientWithCache()
    doh_client = DoHAsyncTransport.get_http_client()
    assert not doh_client.is_closed

    with patch.object(cached_client, "_client", nhentai_client._client):
        await cached_client.close()
    assert nhentai_client._client.is_closed
    assert doh_client.is_closed
    assert DoHAsyncTransport._http_client is None

    dummy = type("Dummy", (), {"_pages": [1]})()
    AutoDiscard(dummy, "_pages", threshold=600)
    assert AutoDiscard._task is not None
    await AutoDiscard.shutdown_all()
    assert AutoDiscard._task is None
    assert len(AutoDiscard._instances) == 0

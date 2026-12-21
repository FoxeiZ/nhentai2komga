# pyright: reportPrivateUsage=false
from __future__ import annotations

from fastapi.testclient import TestClient

from src.app import app
from src.client.nhentai import DoHAsyncTransport, NhentaiClient, NhentaiClientWithCache
from src.manga import AutoDiscard


async def test_dl06_real_lifespan_closes_all_clients() -> None:
    # stop any AutoDiscard background task created on the session loop before TestClient runs its own loop
    await AutoDiscard.shutdown_all()
    # runs in test_zz_lifespan.py so closing singletons does not disturb earlier tests
    with TestClient(app):
        base = NhentaiClient()
        cached = NhentaiClientWithCache()
        assert base is not cached
        assert base._client is not cached._client
        assert not base._client.is_closed
        assert not cached._client.is_closed
        doh_client = DoHAsyncTransport.get_http_client()
        assert not doh_client.is_closed

    assert base._client.is_closed
    assert cached._client.is_closed
    assert doh_client.is_closed
    await NhentaiClient.close_all()

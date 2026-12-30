"""Unit tests untuk optimasi performa server: SmartGZipMiddleware & EdgeStreamFanout."""

from __future__ import annotations

import asyncio
from fastapi.testclient import TestClient


def test_gzip_compresses_static_assets_and_html():
    from src.api.main import app

    with TestClient(app) as client:
        resp = client.get("/", headers={"Accept-Encoding": "gzip"})
        assert resp.status_code == 200
        assert resp.headers.get("content-encoding") == "gzip"

        js_resp = client.get(
            "/static/dashboard/vendor/chart.umd.min.js",
            headers={"Accept-Encoding": "gzip"},
        )
        assert js_resp.status_code == 200
        assert js_resp.headers.get("content-encoding") == "gzip"


def test_edge_stream_fanout_shares_single_upstream_for_multiple_viewers():
    """Beberapa viewer paralel harus berbagi 1 koneksi upstream ke Raspberry Pi."""
    from src.api.main import EdgeStreamFanout

    upstream_opens = 0

    async def fake_upstream(gate_id: str, endpoint: str):
        nonlocal upstream_opens
        upstream_opens += 1
        for i in range(5):
            yield f"--frame\r\nContent-Type: image/jpeg\r\n\r\nFRAME_{i}\r\n".encode()
            await asyncio.sleep(0.01)

    async def _run():
        fanout = EdgeStreamFanout(upstream_factory=fake_upstream)

        async def consume(max_chunks: int = 3):
            out = []
            async for chunk in fanout.subscribe("A", "/stream"):
                out.append(chunk)
                if len(out) >= max_chunks:
                    break
            return out

        r1, r2, r3 = await asyncio.gather(consume(3), consume(3), consume(3))
        assert len(r1) == 3
        assert len(r2) == 3
        assert len(r3) == 3
        assert upstream_opens == 1

    asyncio.run(_run())

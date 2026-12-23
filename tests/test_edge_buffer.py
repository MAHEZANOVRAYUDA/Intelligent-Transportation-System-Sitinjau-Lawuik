"""Unit test untuk EdgeBufferManager dan EdgeSyncClient failover."""

from __future__ import annotations

import tempfile
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from src.edge.buffer import EdgeBufferManager
from src.edge.sync_client import EdgeSyncClient


@pytest.fixture
def temp_buffer():
    with tempfile.TemporaryDirectory() as tmpdir:
        db_path = Path(tmpdir) / "test_buffer.db"
        yield EdgeBufferManager(db_path=db_path)


def test_buffer_enqueue_and_count(temp_buffer: EdgeBufferManager):
    assert temp_buffer.count() == 0

    rec_id = temp_buffer.enqueue(
        gate_id="GERBANG_A",
        arah="MENANJAK",
        timestamp="2026-10-20T10:00:00",
        motor=10,
        mobil=5,
        bus=1,
        truk=2,
        interval_menit=5,
    )
    assert rec_id > 0
    assert temp_buffer.count() == 1


def test_buffer_peek_and_dequeue(temp_buffer: EdgeBufferManager):
    temp_buffer.enqueue("GERBANG_A", "MENANJAK", "2026-10-20T10:00:00", 1, 2, 0, 1)
    temp_buffer.enqueue("GERBANG_A", "MENANJAK", "2026-10-20T10:05:00", 3, 4, 1, 0)

    records = temp_buffer.peek(limit=10)
    assert len(records) == 2
    assert records[0]["motor"] == 1
    assert records[1]["motor"] == 3

    # Dequeue first record
    deleted = temp_buffer.dequeue([records[0]["id"]])
    assert deleted == 1
    assert temp_buffer.count() == 1

    remaining = temp_buffer.peek()
    assert remaining[0]["id"] == records[1]["id"]


def test_sync_client_success(temp_buffer: EdgeBufferManager):
    client = EdgeSyncClient(
        server_url="http://mock-server:8000",
        gate_id="GERBANG_A",
        buffer_manager=temp_buffer,
    )

    with patch("requests.post") as mock_post:
        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_response.json.return_value = {"status": "sukses"}
        mock_post.return_value = mock_response

        success = client.send_or_buffer(
            arah="MENANJAK",
            timestamp="2026-10-20T12:00:00",
            motor=5,
            mobil=10,
            bus=2,
            truk=3,
        )

        assert success is True
        assert temp_buffer.count() == 0
        mock_post.assert_called_once()


def test_sync_client_offline_fallback(temp_buffer: EdgeBufferManager):
    client = EdgeSyncClient(
        server_url="http://mock-server:8000",
        gate_id="GERBANG_A",
        buffer_manager=temp_buffer,
    )

    with patch("requests.post", side_effect=Exception("Connection refused")):
        success = client.send_or_buffer(
            arah="MENANJAK",
            timestamp="2026-10-20T12:00:00",
            motor=5,
            mobil=10,
            bus=2,
            truk=3,
        )

        assert success is False
        assert temp_buffer.count() == 1

        buffered = temp_buffer.peek()[0]
        assert buffered["gate_id"] == "GERBANG_A"
        assert buffered["motor"] == 5


def test_sync_client_flush_recovery(temp_buffer: EdgeBufferManager):
    # Enqueue 2 items manually
    temp_buffer.enqueue("GERBANG_A", "MENANJAK", "2026-10-20T12:00:00", 5, 2, 0, 1)
    temp_buffer.enqueue("GERBANG_A", "MENANJAK", "2026-10-20T12:05:00", 3, 1, 1, 0)
    assert temp_buffer.count() == 2

    client = EdgeSyncClient(
        server_url="http://mock-server:8000",
        gate_id="GERBANG_A",
        buffer_manager=temp_buffer,
    )

    with patch("requests.post") as mock_post:
        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_post.return_value = mock_response

        flushed = client.flush_pending_buffer(batch_size=10)
        assert flushed == 2
        assert temp_buffer.count() == 0


def test_sync_client_skips_empty_offline_enqueue(temp_buffer: EdgeBufferManager):
    client = EdgeSyncClient(
        server_url="http://mock-server:8000",
        gate_id="GERBANG_B",
        buffer_manager=temp_buffer,
    )
    with patch("requests.post", side_effect=Exception("Offline")):
        ok = client.send_or_buffer(
            arah="MENURUN",
            timestamp="2026-12-21T12:00:00",
            motor=0,
            mobil=0,
            bus=0,
            truk=0,
        )
    assert ok is False
    assert temp_buffer.count() == 0


def test_sync_client_flush_increments_retry_and_drops_empty(temp_buffer: EdgeBufferManager):
    # Enqueue 1 empty row and 1 non-empty row
    temp_buffer.enqueue("GERBANG_B", "MENURUN", "2026-12-21T10:00:00", 0, 0, 0, 0)
    temp_buffer.enqueue("GERBANG_B", "MENURUN", "2026-12-21T10:05:00", 2, 1, 0, 0)
    client = EdgeSyncClient(
        server_url="http://mock-server:8000",
        gate_id="GERBANG_B",
        buffer_manager=temp_buffer,
    )
    with patch("requests.post", side_effect=Exception("Timeout")):
        flushed = client.flush_pending_buffer(batch_size=10)

    # Empty row cleared; non-empty row stays with retry_count=1
    assert flushed == 1
    remaining = temp_buffer.peek(limit=10)
    assert len(remaining) == 1
    assert remaining[0]["motor"] == 2
    assert remaining[0]["retry_count"] == 1


def test_buffer_wal_and_retention(tmp_path):
    db_path = tmp_path / "wal_buf.db"
    buf = EdgeBufferManager(db_path=db_path, max_records=100)
    for i in range(105):
        buf.enqueue("GERBANG_B", "MENURUN", f"2026-12-21T10:{i % 60:02d}:00", i, 0, 0, 0)
    assert buf.count() == 100
    assert buf.peek(limit=1)[0]["motor"] == 5

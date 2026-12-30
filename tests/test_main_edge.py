"""Unit tests untuk main_edge.py."""

from __future__ import annotations

from unittest.mock import MagicMock, patch
import pytest

from main_edge import SitinjauEdgeRunner


def test_edge_runner_initialization():
    runner = SitinjauEdgeRunner(
        gate_id="A",
        rtsp_url="rtsp://mock-camera:554/live",
        server_url="http://mock-vps:8000",
        interval_menit=5,
        backend="auto",
    )
    assert runner.gate_id == "A"
    assert runner.rtsp_url == "rtsp://mock-camera:554/live"
    assert runner.server_url == "http://mock-vps:8000"
    assert runner.interval_menit == 5
    assert runner.counts_interval == {"motor": 0, "mobil": 0, "bus": 0, "truck": 0}


def test_edge_runner_dispatch():
    runner = SitinjauEdgeRunner(
        gate_id="A",
        rtsp_url="rtsp://mock-camera:554/live",
        server_url="http://mock-vps:8000",
        interval_menit=5,
        backend="auto",
    )
    runner.counts_interval = {"motor": 12, "mobil": 6, "bus": 1, "truck": 4}

    with patch.object(runner.sync_client, "send_or_buffer") as mock_send:
        mock_send.return_value = True
        runner._dispatch_interval_report()

        mock_send.assert_called_once()
        call_kwargs = mock_send.call_args[1]
        assert call_kwargs["arah"] == "MENANJAK"
        assert call_kwargs["motor"] == 12
        assert call_kwargs["mobil"] == 6
        assert call_kwargs["bus"] == 1
        assert call_kwargs["truk"] == 4
        assert call_kwargs["interval_menit"] == 5

    # Akumulator harus kembali di-reset
        assert runner.counts_interval == {"motor": 0, "mobil": 0, "bus": 0, "truck": 0}


def test_edge_runner_web_stream_init():
    runner = SitinjauEdgeRunner(
        gate_id="B",
        web_stream=True,
        web_port=8081,
    )
    assert runner.gate_id == "B"
    assert runner.web_stream is True
    assert runner.web_port == 8081
    assert runner.stream_holder is not None


def test_edge_stream_holder():
    from main_edge import EdgeStreamHolder

    holder = EdgeStreamHolder()
    assert holder.get_frame() is None
    assert holder.get_metadata() == {}

    dummy_dev_jpeg = b"\xff\xd8\xff\xe0dummy_dev_jpeg_bytes"
    dummy_clean_jpeg = b"\xff\xd8\xff\xe0dummy_clean_jpeg_bytes"
    meta = {"fps": 28.5, "gate": "B", "counts_in": 10, "counts_out": 5}
    
    # Test dual stream: dev mode vs clean mode
    holder.update(annotated_jpeg=dummy_dev_jpeg, metadata=meta, clean_jpeg=dummy_clean_jpeg)

    assert holder.get_frame(mode="clean") == dummy_clean_jpeg
    assert holder.get_frame(mode="dev") == dummy_dev_jpeg
    assert holder.get_metadata() == meta


def test_edge_sync_client_heartbeat():
    from src.edge.sync_client import EdgeSyncClient

    client = EdgeSyncClient(server_url="http://mock-server:8000", gate_id="GERBANG_B")

    with patch("requests.post") as mock_post:
        mock_post.return_value = MagicMock(status_code=200)

        success = client.send_heartbeat(
            backend="hailo",
            fps=30.0,
            total_in=15,
            total_out=12,
            counts_in={"motor": 2, "mobil": 10, "bus": 1, "truck": 2},
            counts_out={"motor": 1, "mobil": 8, "bus": 1, "truck": 2},
            buffer_count=0,
            detection_count=3,
            track_count=2,
        )
        assert success is True
        mock_post.assert_called_once()
        args, kwargs = mock_post.call_args
        assert "/api/edge/heartbeat" in args[0]
        assert kwargs["json"]["gate_id"] == "GERBANG_B"
        assert kwargs["json"]["backend"] == "hailo"
        assert kwargs["json"]["fps"] == 30.0
        assert kwargs["json"]["counts_in"]["mobil"] == 10
        assert kwargs["json"]["counts_out"]["mobil"] == 8
        assert kwargs["json"]["detection_count"] == 3
        assert kwargs["json"]["track_count"] == 2


def test_edge_api_endpoints():
    from fastapi.testclient import TestClient
    from src.api.main import app

    with TestClient(app) as client:
        # Kirim heartbeat dari Gerbang B dengan rincian kelas
        hb_resp = client.post(
            "/api/edge/heartbeat",
            json={
                "gate_id": "B",
                "backend": "hailo",
                "fps": 28.5,
                "total_in": 12,
                "total_out": 8,
                "counts_in": {"motor": 2, "mobil": 8, "bus": 1, "truck": 1},
                "counts_out": {"motor": 1, "mobil": 5, "bus": 1, "truck": 1},
                "buffer_count": 0,
                "detection_count": 4,
                "track_count": 3,
            },
        )
        assert hb_resp.status_code == 200
        assert hb_resp.json()["status"] == "ok"

        # Cek status edge
        status_resp = client.get("/api/edge/status")
        assert status_resp.status_code == 200
        status_data = status_resp.json()
        assert "B" in status_data
        assert status_data["B"]["status"] == "online"
        assert status_data["B"]["backend"] == "hailo"
        assert status_data["B"]["fps"] == 28.5
        assert status_data["B"]["counts"]["in"] == 12
        assert status_data["B"]["counts"]["out"] == 8
        assert status_data["B"]["counts_in"]["mobil"] == 8
        assert status_data["B"]["counts_out"]["mobil"] == 5
        assert status_data["B"]["detection_count"] == 4
        assert status_data["B"]["track_count"] == 3

        # Cek dev state Gerbang B
        dev_resp = client.get("/api/dev/state/B")
        assert dev_resp.status_code == 200
        dev_data = dev_resp.json()
        assert dev_data["mode"] == "edge"
        assert dev_data["counts_in"]["mobil"] == 8
        assert dev_data["counts_out"]["mobil"] == 5
        assert dev_data["classes"]["mobil"] == 13


def test_edge_delta_ingestion_and_snapshot_merge():
    from fastapi.testclient import TestClient
    from src.api.main import app

    with TestClient(app) as client:
        # Kirim heartbeat Gerbang A dengan 3 mobil masuk dan 1 truk masuk
        resp = client.post(
            "/api/edge/heartbeat",
            json={
                "gate_id": "A",
                "backend": "hailo",
                "fps": 25.0,
                "total_in": 4,
                "total_out": 0,
                "counts_in": {"motor": 0, "mobil": 3, "bus": 0, "truck": 1},
                "counts_out": {"motor": 0, "mobil": 0, "bus": 0, "truck": 0},
                "buffer_count": 0,
                "detection_count": 2,
                "track_count": 2,
            },
        )
        assert resp.status_code == 200

        # Verifikasi snapshot monitoring
        snap_resp = client.get("/api/monitoring/current")
        assert snap_resp.status_code == 200
        snap_data = snap_resp.json()

        # 1. gate_counts harus terisi data Gerbang A
        assert "A" in snap_data["gate_counts"]
        assert snap_data["gate_counts"]["A"]["in"]["mobil"] == 3
        assert snap_data["gate_counts"]["A"]["in"]["truck"] == 1

        # 2. today_crossings database harus bertambah
        today = snap_data["today_crossings"]
        assert today["in"]["mobil"] >= 3
        assert today["in"]["truck"] >= 1

        # 3. volume smp/jam harus terhitung aktif
        assert snap_data["volume_q_smp_jam"] > 0


def test_edge_runner_uses_settings_tracking_and_frame_skip(tmp_path):
    """Memastikan SitinjauEdgeRunner membaca parameter tracking/detect_every_n dari settings.yaml dan menahan box saat frame skip."""
    import numpy as np

    runner = SitinjauEdgeRunner(
        gate_id="A",
        rtsp_url="rtsp://mock-camera:554/live",
        server_url="http://mock-vps:8000",
        dataset_interval_sec=30.0,
        dataset_dir=tmp_path,
    )
    assert runner.tracker.association == "quadratic"
    assert runner.tracker.lambda_consistency == pytest.approx(5.0)
    assert runner.tracker.max_distance == 280
    assert runner.detect_every_n >= 1
    assert runner.dataset_capture.enabled is True

    frame = np.zeros((720, 1280, 3), dtype=np.uint8)
    fake_det = [{"bbox": [100, 100, 220, 220], "confidence": 0.9, "class_name": "mobil", "class_coco": "car"}]
    runner.detect_every_n = 2

    with patch.object(runner.detector, "detect", return_value=fake_det) as mock_detect:
        # Frame 1 (ganjil) -> inferensi berjalan
        dets1, tracks1 = runner._process_frame(frame, frame_idx=1)
        assert mock_detect.call_count == 1
        assert len(dets1) == 1
        assert runner.frame_width == 1280
        assert runner.frame_height == 720

        # Frame 2 (genap) -> frame skip menahan deteksi/track terakhir tanpa memanggil YOLO lagi
        dets2, tracks2 = runner._process_frame(frame, frame_idx=2)
        assert mock_detect.call_count == 1
        assert len(dets2) == 1
        assert len(tracks2) == len(tracks1)


def test_edge_http_snapshot_endpoint():
    """Menguji endpoint GET /api/snapshot pada EdgeHTTPHandler."""
    import threading
    from http.server import ThreadingHTTPServer
    import urllib.request
    from main_edge import EdgeHTTPHandler, EdgeStreamHolder

    holder = EdgeStreamHolder()
    clean_bytes = b"\xff\xd8\xff\xe0clean_snapshot_bytes"
    holder.update(annotated_jpeg=b"\xff\xd8\xff\xe0dev", metadata={"gate": "A"}, clean_jpeg=clean_bytes)

    EdgeHTTPHandler.stream_holder = holder
    server = ThreadingHTTPServer(("127.0.0.1", 0), EdgeHTTPHandler)
    port = server.server_address[1]
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/snapshot", timeout=2.0) as resp:
            assert resp.status == 200
            assert resp.headers.get("Content-Type") == "image/jpeg"
            assert resp.read() == clean_bytes
    finally:
        server.shutdown()
        server.server_close()


def test_dual_gate_mode_enabled_when_gate_b_edge_active(monkeypatch):
    """Memastikan occupancy_manager mengaktifkan dual-gate mode saat Gerbang B memakai Edge Node meski GATE_B_RTSP_URL kosong."""
    from fastapi.testclient import TestClient
    from src.api import state
    from src.api.main import app
    from src.config import get_settings

    raw, env = get_settings()
    monkeypatch.setattr(env, "gate_b_rtsp_url", "")
    monkeypatch.setattr(env, "gate_b_mode", "edge")
    state.occupancy_manager.set_dual_gate_mode(False)

    with TestClient(app) as client:
        assert state.occupancy_manager._dual_gate_mode is True
        state.occupancy_manager.set_dual_gate_mode(False)
        resp = client.post(
            "/api/edge/heartbeat",
            json={
                "gate_id": "B",
                "backend": "hailo",
                "fps": 26.0,
                "counts_in": {"motor": 0, "mobil": 1, "bus": 0, "truck": 0},
                "counts_out": {"motor": 0, "mobil": 0, "bus": 0, "truck": 0},
            },
        )
        assert resp.status_code == 200
        assert state.occupancy_manager._dual_gate_mode is True


def test_mask_rtsp_url():
    from main_edge import _mask_rtsp_url

    raw = "rtsp://admin:dummytestpass@192.0.2.10:5543/0123456789abcdef0123456789abcdef/live/channel0"
    masked = _mask_rtsp_url(raw)
    assert "dummytestpass" not in masked
    assert "0123456789abcdef0123456789abcdef" not in masked
    assert "192.0.2.10:5543" in masked
    assert _mask_rtsp_url("") == "Demo/Webcam"


def test_lapor_lalin_offline_replay_idempotency_and_timestamp():
    from datetime import datetime
    from fastapi.testclient import TestClient
    from src.api.main import app
    from src.storage.database import VehicleCrossing, get_session

    with TestClient(app) as client:
        # Simulasikan Gate B baru saja mengirim heartbeat online
        client.post(
            "/api/edge/heartbeat",
            json={"gate_id": "B", "backend": "hailo", "fps": 19.5, "camera_connected": True},
        )
        # Kirim replay lama (2 hari lalu) meski heartbeat baru saja aktif
        payload = {
            "gate_id": "GERBANG_B",
            "arah": "MENURUN",
            "timestamp": "2026-12-20T22:15:00",
            "motor": 2,
            "mobil": 3,
            "bus": 1,
            "truk": 0,
            "interval_menit": 5,
            "batch_id": f"test-replay-batch-{int(__import__('time').time() * 1000)}",
        }
        r1 = client.post("/api/lapor-lalin", json=payload)
        assert r1.status_code == 200
        d1 = r1.json()
        assert d1["is_replay"] is True
        assert d1["saved_crossings"] == 6
        assert d1["duplicate"] is False

        # Kirim ulang batch yang sama -> harus terdeteksi duplikat & tidak double-save
        r2 = client.post("/api/lapor-lalin", json=payload)
        assert r2.status_code == 200
        d2 = r2.json()
        assert d2["duplicate"] is True
        assert d2["saved_crossings"] == 0

        # Verifikasi timestamp asli tersimpan di DB (cek delta +6 & bersihkan sisa test)
        sess = get_session()
        try:
            rows = (
                sess.query(VehicleCrossing)
                .filter(VehicleCrossing.gate_id == "B", VehicleCrossing.timestamp == datetime(2026, 12, 20, 22, 15, 0))
                .all()
            )
            assert len(rows) >= 6
            for row in rows:
                sess.delete(row)
            sess.commit()
        finally:
            sess.close()


def test_delta_baseline_guard_prevents_startup_flood():
    from src.api import state
    from src.api.main import _process_edge_vehicle_deltas
    from src.storage.database import VehicleCrossing, get_session

    # Reset state delta Gate A seperti saat server baru restart
    node = state.edge_nodes["A"]
    node["delta_initialized"] = False
    node["last_processed_in"] = {"motor": 0, "mobil": 0, "bus": 0, "truck": 0}
    node["last_processed_out"] = {"motor": 0, "mobil": 0, "bus": 0, "truck": 0}

    sess = get_session()
    try:
        before = sess.query(VehicleCrossing).filter(VehicleCrossing.gate_id == "A").count()
    finally:
        sess.close()

    # Heartbeat pertama membawa counter kumulatif besar (mis. 5000 kendaraan)
    _process_edge_vehicle_deltas(
        "A",
        {"motor": 1000, "mobil": 2500, "bus": 500, "truck": 1000},
        {"motor": 100, "mobil": 200, "bus": 50, "truck": 50},
    )

    sess = get_session()
    try:
        after = sess.query(VehicleCrossing).filter(VehicleCrossing.gate_id == "A").count()
    finally:
        sess.close()

    # Harus dijadikan baseline saja (0 insert), lalu delta berikutnya berjalan normal
    assert after == before
    assert node["delta_initialized"] is True
    assert node["last_processed_in"]["mobil"] == 2500

    _process_edge_vehicle_deltas(
        "A",
        {"motor": 1000, "mobil": 2502, "bus": 500, "truck": 1000},
        {"motor": 100, "mobil": 200, "bus": 50, "truck": 50},
    )
    sess = get_session()
    try:
        after_inc = sess.query(VehicleCrossing).filter(VehicleCrossing.gate_id == "A").count()
    finally:
        sess.close()
    assert after_inc == before + 2


def test_edge_runner_skips_annotate_when_no_dev_viewer():
    """annotate_frame tidak boleh dipanggil saat hanya ada viewer clean stream (hemat CPU Pi 5)."""
    import numpy as np

    runner = SitinjauEdgeRunner(
        gate_id="A",
        rtsp_url="rtsp://mock-camera:554/live",
        web_stream=True,
        preview=False,
    )
    assert runner.stream_holder is not None
    runner.stream_holder.register_viewer("clean")
    frame = np.zeros((720, 1280, 3), dtype=np.uint8)

    with patch("main_edge.annotate_frame") as mock_annotate:
        runner._render_and_publish_frame(frame, tracks=[], detections=[])
        mock_annotate.assert_not_called()
        assert runner.stream_holder.get_frame(mode="clean") is not None

    # Saat viewer dev bergabung, annotate_frame barulah dipanggil
    runner.stream_holder.register_viewer("dev")
    with patch("main_edge.annotate_frame", return_value=frame) as mock_annotate:
        runner._render_and_publish_frame(frame, tracks=[], detections=[])
        mock_annotate.assert_called_once()
        assert runner.stream_holder.get_frame(mode="dev") is not None

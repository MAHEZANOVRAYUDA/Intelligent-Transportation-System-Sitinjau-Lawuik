"""Unit tests untuk pengumpulan foto dataset otomatis dengan batas kuota disk."""

from __future__ import annotations

import os
import time
from pathlib import Path

import numpy as np

from src.edge.dataset_capture import DatasetCaptureManager


def _make_dummy_frame(width: int = 320, height: int = 180) -> np.ndarray:
    rng = np.random.default_rng(42)
    return rng.integers(0, 255, size=(height, width, 3), dtype=np.uint8)


def test_dataset_capture_disabled_by_default(tmp_path: Path):
    mgr = DatasetCaptureManager(output_dir=tmp_path, gate_id="A", interval_sec=0.0)
    frame = _make_dummy_frame()
    saved = mgr.maybe_capture(frame, now=1000.0)
    assert saved is None
    assert list(tmp_path.rglob("*.jpg")) == []


def test_dataset_capture_interval_saves_clean_frame(tmp_path: Path):
    mgr = DatasetCaptureManager(
        output_dir=tmp_path,
        gate_id="A",
        interval_sec=30.0,
        max_mb=50.0,
        jpeg_quality=85,
    )
    frame = _make_dummy_frame()

    # Tangkapan pertama pada t=1000.0 harus menyimpan file
    p1 = mgr.maybe_capture(frame, now=1000.0)
    assert p1 is not None
    assert p1.exists()
    assert "gate_A" in str(p1)

    # Pada t=1010.0 (< 30 detik), belum waktunya menyimpan lagi
    p2 = mgr.maybe_capture(frame, now=1010.0)
    assert p2 is None

    # Pada t=1031.0 (>= 30 detik), simpan foto berikutnya
    p3 = mgr.maybe_capture(frame, now=1031.0)
    assert p3 is not None
    assert p3.exists()
    assert p3 != p1


def test_dataset_capture_hard_example_trigger_respects_cooldown(tmp_path: Path):
    mgr = DatasetCaptureManager(
        output_dir=tmp_path,
        gate_id="B",
        interval_sec=300.0,
        hard_example_cooldown_sec=15.0,
        capture_hard_examples=True,
    )
    frame = _make_dummy_frame()

    # Tangkapan interval awal pada t=1000
    assert mgr.maybe_capture(frame, now=1000.0) is not None

    # Deteksi dengan confidence rendah (0.22) memicu hard example pada t=1020
    low_conf_dets = [{"bbox": [10, 10, 100, 100], "confidence": 0.22, "class_name": "truck"}]
    p_hard = mgr.maybe_capture(frame, detections=low_conf_dets, now=1020.0)
    assert p_hard is not None
    assert "_hard" in p_hard.name

    # Dalam masa cooldown (t=1025), tidak menyimpan lagi
    assert mgr.maybe_capture(frame, detections=low_conf_dets, now=1025.0) is None


def test_dataset_capture_enforces_disk_quota_fifo(tmp_path: Path):
    # 5 frame noise 640x360 @ quality 90 ~ 500-700 KB total; kuota 0.25 MB (~256 KB) harus menyisakan file terbaru saja
    mgr = DatasetCaptureManager(
        output_dir=tmp_path,
        gate_id="A",
        interval_sec=1.0,
        max_mb=0.25,
        jpeg_quality=90,
    )
    frame = _make_dummy_frame(640, 360)

    saved_paths: list[Path] = []
    for idx in range(5):
        p = mgr.maybe_capture(frame, now=2000.0 + idx * 2.0)
        assert p is not None
        # Pastikan mtime berbeda berurutan untuk uji deterministik FIFO
        os.utime(p, (2000.0 + idx * 2.0, 2000.0 + idx * 2.0))
        saved_paths.append(p)

    # Jalankan enforcement kuota setelah semua file ditulis
    mgr.enforce_quota()
    remaining = sorted(tmp_path.rglob("*.jpg"))
    total_bytes = sum(f.stat().st_size for f in remaining)
    assert 1 <= len(remaining) < len(saved_paths)
    assert total_bytes <= int(0.25 * 1024 * 1024)
    # File paling baru harus dipertahankan
    assert saved_paths[-1] in remaining


def test_dataset_capture_async_write_non_blocking(tmp_path: Path):
    """Mode async_write=True harus menulis foto di background thread tanpa memblokir loop video."""
    mgr = DatasetCaptureManager(
        output_dir=tmp_path,
        gate_id="A",
        interval_sec=1.0,
        max_mb=50.0,
        jpeg_quality=85,
        async_write=True,
    )
    try:
        frame = _make_dummy_frame(320, 180)
        p = mgr.maybe_capture(frame, now=3000.0)
        assert p is not None
        # Tunggu background writer menyelesaikan penulisan file
        mgr.flush(timeout=3.0)
        saved_files = list(tmp_path.rglob("*.jpg"))
        assert len(saved_files) == 1
        assert saved_files[0].stat().st_size > 0
    finally:
        mgr.close()

"""Pengumpul foto dataset otomatis di Edge Node dengan batas kuota disk (FIFO)."""

from __future__ import annotations

import logging
import os
import queue
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any

import cv2
import numpy as np

logger = logging.getLogger(__name__)


class DatasetCaptureManager:
    """Menyimpan frame kamera bersih (tanpa bounding box) untuk keperluan fine-tuning YOLO."""

    def __init__(
        self,
        output_dir: str | Path = "data/frames",
        gate_id: str = "A",
        interval_sec: float = 0.0,
        max_mb: float = 4096.0,
        jpeg_quality: int = 92,
        capture_hard_examples: bool = False,
        hard_example_conf_max: float = 0.35,
        hard_example_cooldown_sec: float = 15.0,
        quota_check_every_n: int = 20,
        async_write: bool = False,
        queue_size: int = 2,
    ):
        self.output_dir = Path(output_dir)
        self.gate_id = gate_id.upper()
        self.interval_sec = max(0.0, float(interval_sec))
        self.max_bytes = max(0, int(float(max_mb) * 1024 * 1024))
        self.jpeg_quality = int(min(100, max(50, jpeg_quality)))
        self.capture_hard_examples = bool(capture_hard_examples)
        self.hard_example_conf_max = float(hard_example_conf_max)
        self.hard_example_cooldown_sec = max(1.0, float(hard_example_cooldown_sec))
        self.quota_check_every_n = max(1, int(quota_check_every_n))
        self.async_write = bool(async_write)

        self._last_interval_capture: float = 0.0
        self._last_hard_capture: float = 0.0
        self._saved_since_quota_check: int = 0
        self._queue: queue.Queue | None = None
        self._stop_event = threading.Event()
        self._worker_thread: threading.Thread | None = None

        if self.async_write and self.enabled:
            self._start_writer_thread(max(1, int(queue_size)))

    def _start_writer_thread(self, queue_size: int) -> None:
        self._queue = queue.Queue(maxsize=queue_size)
        self._worker_thread = threading.Thread(
            target=self._writer_loop,
            name=f"dataset-writer-{self.gate_id}",
            daemon=True,
        )
        self._worker_thread.start()

    def _writer_loop(self) -> None:
        assert self._queue is not None
        while not self._stop_event.is_set() or not self._queue.empty():
            try:
                item = self._queue.get(timeout=0.2)
            except queue.Empty:
                continue
            try:
                if item is None:
                    break
                frame, trigger, ts, target_path = item
                self._write_frame_sync(frame, trigger=trigger, ts=ts, target_path=target_path)
            except Exception as exc:
                logger.warning("Gagal menulis frame dataset async: %s", exc)
            finally:
                self._queue.task_done()

    def flush(self, timeout: float = 3.0) -> None:
        """Menunggu seluruh antrean penulisan async selesai (untuk pengujian/shutdown)."""
        if self._queue is None:
            return
        deadline = time.monotonic() + max(0.1, float(timeout))
        while self._queue.unfinished_tasks > 0 and time.monotonic() < deadline:
            time.sleep(0.02)

    def close(self, timeout: float = 2.0) -> None:
        """Menghentikan background writer thread dengan aman."""
        self._stop_event.set()
        if self._queue is not None:
            try:
                self._queue.put_nowait(None)
            except queue.Full:
                pass
        if self._worker_thread is not None and self._worker_thread.is_alive():
            self._worker_thread.join(timeout=timeout)

    def _build_target_path(self, trigger: str, ts: float) -> Path:
        dt = datetime.fromtimestamp(ts)
        day_dir = self.output_dir / f"gate_{self.gate_id}" / dt.strftime("%Y-%m-%d")
        filename = f"{dt.strftime('%H%M%S_%f')[:10]}_{trigger}.jpg"
        return day_dir / filename

    @property
    def enabled(self) -> bool:
        return self.interval_sec > 0.0 or self.capture_hard_examples

    def _has_hard_example(self, detections: list[dict[str, Any]] | None) -> bool:
        if not detections:
            return False
        return any(
            0.0 < float(det.get("confidence", 1.0)) <= self.hard_example_conf_max
            for det in detections
        )

    def maybe_capture(
        self,
        frame: np.ndarray,
        detections: list[dict[str, Any]] | None = None,
        now: float | None = None,
    ) -> Path | None:
        """Evaluasi apakah frame saat ini perlu disimpan sebagai dataset dan kembalikan path-nya."""
        if not self.enabled or frame is None or frame.size == 0:
            return None

        ts = time.time() if now is None else float(now)
        trigger: str | None = None

        if self.interval_sec > 0.0 and (
            self._last_interval_capture == 0.0
            or (ts - self._last_interval_capture) >= self.interval_sec
        ):
            trigger = "interval"
            self._last_interval_capture = ts
        elif (
            self.capture_hard_examples
            and self._has_hard_example(detections)
            and (ts - self._last_hard_capture) >= self.hard_example_cooldown_sec
        ):
            trigger = "hard"
            self._last_hard_capture = ts

        if trigger is None:
            return None

        return self._save_frame(frame, trigger=trigger, ts=ts)

    def _save_frame(self, frame: np.ndarray, trigger: str, ts: float) -> Path | None:
        target_path = self._build_target_path(trigger=trigger, ts=ts)
        if self.async_write and self._queue is not None:
            try:
                self._queue.put_nowait((frame.copy(), trigger, ts, target_path))
                return target_path
            except queue.Full:
                # Jangan pernah memblokir loop video utama jika SD card sedang sibuk
                return None
        return self._write_frame_sync(frame, trigger=trigger, ts=ts, target_path=target_path)

    def _write_frame_sync(
        self,
        frame: np.ndarray,
        trigger: str,
        ts: float,
        target_path: Path | None = None,
    ) -> Path | None:
        if target_path is None:
            target_path = self._build_target_path(trigger=trigger, ts=ts)
        target_path.parent.mkdir(parents=True, exist_ok=True)

        ok, buf = cv2.imencode(".jpg", frame, [int(cv2.IMWRITE_JPEG_QUALITY), self.jpeg_quality])
        if not ok:
            logger.warning("Gagal meng-encode frame dataset %s", target_path)
            return None

        # Atomic write agar mati listrik mendadak tidak menyisakan file JPEG korup
        tmp_path = target_path.with_suffix(".tmp")
        tmp_path.write_bytes(buf.tobytes())
        os.replace(tmp_path, target_path)
        self._saved_since_quota_check += 1
        if self._saved_since_quota_check >= self.quota_check_every_n:
            self._saved_since_quota_check = 0
            self.enforce_quota()
        return target_path

    def enforce_quota(self) -> int:
        """Hapus foto dataset paling lama secara FIFO jika total ukuran melebihi batas kuota."""
        if self.max_bytes <= 0:
            return 0
        gate_root = self.output_dir / f"gate_{self.gate_id}"
        if not gate_root.exists():
            return 0

        files: list[tuple[float, int, Path]] = []
        total_bytes = 0
        for p in gate_root.rglob("*.jpg"):
            try:
                st = p.stat()
                total_bytes += st.st_size
                files.append((st.st_mtime, st.st_size, p))
            except OSError:
                continue

        if total_bytes <= self.max_bytes:
            return 0

        files.sort(key=lambda item: item[0])
        deleted = 0
        for _, size, path in files:
            if total_bytes <= self.max_bytes:
                break
            try:
                path.unlink(missing_ok=True)
                total_bytes -= size
                deleted += 1
            except OSError:
                continue

        if deleted > 0:
            logger.info(
                "[DATASET QUOTA] Menghapus %d foto terlama di %s (sisa %.2f MB).",
                deleted,
                gate_root,
                total_bytes / (1024 * 1024),
            )
        return deleted

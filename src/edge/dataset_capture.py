"""Pengumpul foto dataset otomatis di Edge Node dengan batas kuota disk (FIFO)."""

from __future__ import annotations

import logging
import os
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

        self._last_interval_capture: float = 0.0
        self._last_hard_capture: float = 0.0
        self._saved_since_quota_check: int = 0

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
        dt = datetime.fromtimestamp(ts)
        day_dir = self.output_dir / f"gate_{self.gate_id}" / dt.strftime("%Y-%m-%d")
        day_dir.mkdir(parents=True, exist_ok=True)

        filename = f"{dt.strftime('%H%M%S_%f')[:10]}_{trigger}.jpg"
        target_path = day_dir / filename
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

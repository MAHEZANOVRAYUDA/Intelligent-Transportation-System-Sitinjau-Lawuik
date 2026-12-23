"""
Program Utama Edge Computing untuk Raspberry Pi 5 + Hailo-8L NPU
Sistem Monitoring Kemacetan Sitinjau Lauik (Gerbang A / B)
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
from datetime import datetime
from http.server import BaseHTTPRequestHandler, HTTPServer, ThreadingHTTPServer
from pathlib import Path

import cv2
import numpy as np

from src.config import ensure_directories, get_gate_config, get_settings, persist_gate_calibration
from src.counting.line_counter import CrossingDirection, LineCounter
from src.detection.detector import VehicleDetector
from src.detection.tracker import SimpleTracker
from src.detection.visualizer import annotate_frame
from src.edge.buffer import EdgeBufferManager
from src.edge.dataset_capture import DatasetCaptureManager
from src.edge.sync_client import EdgeSyncClient

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] [%(name)s] %(message)s",
)
logger = logging.getLogger("SitinjauEdge")


def _mask_rtsp_url(url: str) -> str:
    """Menyamarkan password dan token path pada URL RTSP agar tidak bocor ke log."""
    if not url:
        return "Demo/Webcam"
    masked = re.sub(r"(rtsp://[^:@/]+:)[^@/]+@", r"\1***@", url)
    masked = re.sub(r"/[0-9a-fA-F]{16,}/", "/***/", masked)
    return masked


def _collect_system_health() -> dict:
    """Mengumpulkan telemetri kesehatan dasar Raspberry Pi (suhu, tegangan, disk, RAM, uptime)."""
    health: dict = {}
    try:
        with open("/proc/uptime", "r", encoding="utf-8") as f:
            health["uptime_sec"] = int(float(f.read().split()[0]))
    except Exception:
        pass
    try:
        with open("/sys/class/thermal/thermal_zone0/temp", "r", encoding="utf-8") as f:
            health["cpu_temp_c"] = round(int(f.read().strip()) / 1000.0, 1)
    except Exception:
        pass
    try:
        du = shutil.disk_usage("/")
        health["disk_used_pct"] = round((du.used / du.total) * 100.0, 1) if du.total else 0.0
    except Exception:
        pass
    try:
        meminfo = {}
        with open("/proc/meminfo", "r", encoding="utf-8") as f:
            for line in f:
                parts = line.split()
                if len(parts) >= 2:
                    meminfo[parts[0].rstrip(":")] = int(parts[1])
        total = meminfo.get("MemTotal", 0)
        avail = meminfo.get("MemAvailable", 0)
        if total > 0:
            health["ram_used_pct"] = round(((total - avail) / total) * 100.0, 1)
    except Exception:
        pass
    if shutil.which("vcgencmd"):
        try:
            out = subprocess.check_output(["vcgencmd", "get_throttled"], text=True, timeout=1.5).strip()
            if "=" in out:
                health["throttled"] = out.split("=", 1)[1].strip()
        except Exception:
            pass
    return health



class EdgeStreamHolder:
    """Buffer frame gambar JPEG (bersih & teranotasi) dan metadata performa NPU untuk web streaming."""

    def __init__(self, stale_timeout_sec: float = 10.0):
        self._lock = threading.Lock()
        self._cond = threading.Condition(self._lock)
        self._latest_jpeg: bytes | None = None
        self._clean_jpeg: bytes | None = None
        self._metadata: dict = {}
        self._last_update: float = 0.0
        self._seq: int = 0
        self._clean_viewers: int = 0
        self._dev_viewers: int = 0
        self._stale_timeout_sec = stale_timeout_sec

    def register_viewer(self, mode: str = "clean") -> None:
        with self._lock:
            if mode == "dev":
                self._dev_viewers += 1
            else:
                self._clean_viewers += 1

    def unregister_viewer(self, mode: str = "clean") -> None:
        with self._lock:
            if mode == "dev":
                self._dev_viewers = max(0, self._dev_viewers - 1)
            else:
                self._clean_viewers = max(0, self._clean_viewers - 1)

    def has_viewer(self, mode: str = "clean") -> bool:
        with self._lock:
            return (self._dev_viewers > 0) if mode == "dev" else (self._clean_viewers > 0)

    def update(self, annotated_jpeg: bytes | None, metadata: dict, clean_jpeg: bytes | None = None) -> None:
        with self._cond:
            if annotated_jpeg is not None:
                self._latest_jpeg = annotated_jpeg
            if clean_jpeg is not None:
                self._clean_jpeg = clean_jpeg
            self._metadata = metadata
            self._last_update = time.time()
            self._seq += 1
            self._cond.notify_all()

    def mark_disconnected(self, gate_id: str, backend: str, counts_in: dict, counts_out: dict, buffer_count: int) -> None:
        """Bersihkan frame lama saat kamera RTSP terputus agar dashboard tidak menampilkan gambar beku."""
        with self._cond:
            self._latest_jpeg = None
            self._clean_jpeg = None
            self._last_update = 0.0
            self._metadata = {
                "gate": gate_id,
                "backend": backend,
                "fps": 0.0,
                "camera_connected": False,
                "counts_in": counts_in,
                "counts_out": counts_out,
                "buffer_count": buffer_count,
            }
            self._cond.notify_all()

    def get_frame(self, mode: str = "clean") -> bytes | None:
        """Mengambil frame MJPEG: 'clean' (frame CCTV asli) atau 'dev' (frame dengan bounding box)."""
        with self._lock:
            if self._last_update <= 0.0 or (time.time() - self._last_update) > self._stale_timeout_sec:
                return None
            if mode == "dev":
                return self._latest_jpeg or self._clean_jpeg
            return self._clean_jpeg or self._latest_jpeg

    def wait_for_frame(
        self,
        mode: str = "clean",
        last_seq: int = -1,
        timeout: float = 0.5,
    ) -> tuple[bytes | None, int]:
        """Menunggu frame baru agar client MJPEG tidak menerima frame duplikat."""
        with self._cond:
            if self._seq == last_seq:
                self._cond.wait(timeout=timeout)
            if self._last_update <= 0.0 or (time.time() - self._last_update) > self._stale_timeout_sec:
                return None, self._seq
            if self._seq == last_seq:
                return None, self._seq
            frame = (self._latest_jpeg or self._clean_jpeg) if mode == "dev" else (self._clean_jpeg or self._latest_jpeg)
            return frame, self._seq

    def get_metadata(self) -> dict:
        with self._lock:
            meta = self._metadata.copy()
            if meta and (self._last_update <= 0.0 or (time.time() - self._last_update) > self._stale_timeout_sec):
                meta["fps"] = 0.0
                meta["camera_connected"] = False
            return meta


class EdgeHTTPHandler(BaseHTTPRequestHandler):
    """Handler HTTP ringan untuk stream MJPEG dan dashboard onsite Raspberry Pi."""

    stream_holder: EdgeStreamHolder | None = None
    stream_interval_sec: float = 0.066

    def log_message(self, format: str, *args) -> None:
        # Menekan log akses HTTP agar log inferensi terminal tetap bersih
        pass

    def do_GET(self) -> None:
        if self.path in ("/", "/index.html"):
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            meta = self.stream_holder.get_metadata() if self.stream_holder else {}
            gate = meta.get("gate", "Edge")
            backend = meta.get("backend", "Hailo-8L")
            html = f"""<!DOCTYPE html>
<html lang="id">
<head>
  <meta charset="utf-8">
  <title>Sitinjau Edge — Gerbang {gate}</title>
  <meta name="viewport" content="width=device-width, initial-scale=1.0">
  <style>
    :root {{
      --bg: #090d16;
      --card: #131b2e;
      --accent: #2563eb;
      --text: #f1f5f9;
      --text-muted: #94a3b8;
      --success: #10b981;
      --border: rgba(255, 255, 255, 0.08);
    }}
    * {{ box-sizing: border-box; margin: 0; padding: 0; }}
    body {{
      background: var(--bg);
      color: var(--text);
      font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
      padding: 1.5rem;
      display: flex;
      flex-direction: column;
      align-items: center;
      min-height: 100vh;
    }}
    .header {{
      width: 100%;
      max-width: 960px;
      display: flex;
      justify-content: space-between;
      align-items: center;
      margin-bottom: 1.25rem;
      padding: 0.875rem 1.25rem;
      background: var(--card);
      border-radius: 12px;
      border: 1px solid var(--border);
    }}
    .badge {{
      display: inline-flex;
      align-items: center;
      gap: 6px;
      padding: 4px 12px;
      border-radius: 9999px;
      font-size: 0.8rem;
      font-weight: 600;
      background: rgba(16, 185, 129, 0.15);
      color: var(--success);
    }}
    .badge-dot {{
      width: 8px;
      height: 8px;
      border-radius: 50%;
      background: var(--success);
      box-shadow: 0 0 8px var(--success);
      animation: pulse 2s infinite;
    }}
    @keyframes pulse {{
      0%, 100% {{ opacity: 1; }}
      50% {{ opacity: 0.4; }}
    }}
    .video-container {{
      width: 100%;
      max-width: 960px;
      position: relative;
      background: #000;
      border-radius: 16px;
      overflow: hidden;
      border: 1px solid var(--border);
      box-shadow: 0 20px 40px rgba(0, 0, 0, 0.6);
      aspect-ratio: 16 / 9;
      display: flex;
      align-items: center;
      justify-content: center;
    }}
    .video-container img {{
      width: 100%;
      height: 100%;
      object-fit: contain;
    }}
    .stats-grid {{
      width: 100%;
      max-width: 960px;
      display: grid;
      grid-template-columns: repeat(auto-fit, minmax(200px, 1fr));
      gap: 1rem;
      margin-top: 1.25rem;
    }}
    .stat-card {{
      background: var(--card);
      padding: 1rem 1.25rem;
      border-radius: 12px;
      border: 1px solid var(--border);
    }}
    .stat-title {{
      font-size: 0.8rem;
      text-transform: uppercase;
      letter-spacing: 0.05em;
      color: var(--text-muted);
      margin-bottom: 0.35rem;
    }}
    .stat-value {{
      font-size: 1.6rem;
      font-weight: 700;
      color: #fff;
    }}
  </style>
</head>
<body>
  <div class="header">
    <div>
      <h2 style="font-size: 1.25rem; font-weight: 700;">Sitinjau Lauik — Edge Node Gerbang {gate}</h2>
      <p style="font-size: 0.85rem; color: var(--text-muted);">Hardware: Raspberry Pi 5 + Hailo-8L NPU ({backend})</p>
    </div>
    <div class="badge">
      <span class="badge-dot"></span>
      <span>NPU ACTIVE</span>
    </div>
  </div>
  <div class="video-container">
    <img src="/stream" alt="Live Edge NPU Stream">
  </div>
  <div class="stats-grid">
    <div class="stat-card">
      <div class="stat-title">NPU Inference FPS</div>
      <div class="stat-value" id="val-fps">-- FPS</div>
    </div>
    <div class="stat-card">
      <div class="stat-title">Total Kendaraan Masuk</div>
      <div class="stat-value" id="val-in">--</div>
    </div>
    <div class="stat-card">
      <div class="stat-title">Total Kendaraan Keluar</div>
      <div class="stat-value" id="val-out">--</div>
    </div>
    <div class="stat-card">
      <div class="stat-title">Buffer Antrean Offline</div>
      <div class="stat-value" id="val-buf">0 rekaman</div>
    </div>
  </div>
  <script>
    function sumCounts(val) {{
      if (val && typeof val === 'object') {{
        return Object.values(val).reduce((acc, n) => acc + (Number(n) || 0), 0);
      }}
      return Number(val) || 0;
    }}
    async function updateStats() {{
      try {{
        const res = await fetch('/api/status');
        if (res.ok) {{
          const d = await res.json();
          document.getElementById('val-fps').textContent = (d.fps || 0).toFixed(1) + ' FPS';
          document.getElementById('val-in').textContent = sumCounts(d.counts_in);
          document.getElementById('val-out').textContent = sumCounts(d.counts_out);
          document.getElementById('val-buf').textContent = (d.buffer_count ?? 0) + ' rekaman';
        }}
      }} catch (e) {{}}
    }}
    setInterval(updateStats, 1000);
    updateStats();
  </script>
</body>
</html>"""
            self.wfile.write(html.encode("utf-8"))
        elif self.path == "/api/status":
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Access-Control-Allow-Origin", "*")
            self.end_headers()
            meta = self.stream_holder.get_metadata() if self.stream_holder else {}
            self.wfile.write(json.dumps(meta).encode("utf-8"))
        elif self.path == "/api/snapshot":
            frame = self.stream_holder.get_frame(mode="clean") if self.stream_holder else None
            if not frame:
                self.send_response(503)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(json.dumps({"error": "Belum ada frame kamera aktif"}).encode("utf-8"))
                return
            self.send_response(200)
            self.send_header("Content-Type", "image/jpeg")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(frame)))
            self.end_headers()
            self.wfile.write(frame)
        elif self.path.startswith("/stream"):
            stream_mode = "dev" if "/stream/dev" in self.path else "clean"
            self.send_response(200)
            self.send_header("Content-Type", "multipart/x-mixed-replace; boundary=frame")
            self.send_header("Cache-Control", "no-cache, no-store, must-revalidate")
            self.send_header("Pragma", "no-cache")
            self.send_header("X-Accel-Buffering", "no")
            self.end_headers()
            holder = self.stream_holder
            if holder:
                holder.register_viewer(stream_mode)
            try:
                last_seq = -1
                last_sent = 0.0
                while True:
                    if not holder:
                        time.sleep(self.stream_interval_sec)
                        continue
                    frame, seq = holder.wait_for_frame(mode=stream_mode, last_seq=last_seq, timeout=0.5)
                    if frame is None:
                        continue
                    now_ts = time.monotonic()
                    elapsed = now_ts - last_sent
                    if last_sent > 0.0 and elapsed < self.stream_interval_sec:
                        time.sleep(self.stream_interval_sec - elapsed)
                    last_seq = seq
                    last_sent = time.monotonic()
                    header = (
                        b"--frame\r\n"
                        b"Content-Type: image/jpeg\r\n"
                        b"Content-Length: " + str(len(frame)).encode("ascii") + b"\r\n\r\n"
                    )
                    self.wfile.write(header + frame + b"\r\n")
                    self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError, OSError):
                pass
            finally:
                if holder:
                    holder.unregister_viewer(stream_mode)
        else:
            self.send_response(404)
            self.end_headers()


def start_edge_web_server(
    stream_holder: EdgeStreamHolder,
    port: int = 8080,
    stream_fps: float = 15.0,
) -> ThreadingHTTPServer:
    """Menjalankan HTTP server MJPEG di thread terpisah (multi-threaded untuk stream bersamaan)."""
    EdgeHTTPHandler.stream_holder = stream_holder
    EdgeHTTPHandler.stream_interval_sec = max(0.03, 1.0 / max(1.0, float(stream_fps)))
    server = ThreadingHTTPServer(("0.0.0.0", port), EdgeHTTPHandler)
    server.daemon_threads = True
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    logger.info("Edge Live Web Stream aktif di http://0.0.0.0:%d", port)
    return server


class SitinjauEdgeRunner:
    """Runner deteksi & counting mandiri untuk node Raspberry Pi 5 di lapangan."""

    def __init__(
        self,
        gate_id: str = "A",
        rtsp_url: str | None = None,
        server_url: str | None = None,
        interval_menit: int = 5,
        backend: str = "auto",
        preview: bool = False,
        web_stream: bool = False,
        web_port: int = 8080,
        dataset_interval_sec: float | None = None,
        dataset_max_mb: float | None = None,
        dataset_hard_examples: bool | None = None,
        dataset_dir: str | Path = "data/frames",
        stream_fps: float | None = None,
        stream_quality: int | None = None,
    ):
        self.gate_id = gate_id.upper()
        self.interval_menit = max(1, interval_menit)
        self.backend = backend
        self.preview = preview
        self.web_stream = web_stream
        self.web_port = web_port
        self.stream_holder = EdgeStreamHolder() if (self.web_stream or self.preview) else None
        self.running = False
        self.camera_connected = False
        self.last_heartbeat_time = 0.0

        # Muat konfigurasi gerbang & tracking
        raw_settings, env = get_settings()
        self.gate_cfg = get_gate_config(self.gate_id)
        if self.gate_cfg is None:
            raise ValueError(f"Konfigurasi untuk gerbang '{self.gate_id}' tidak ditemukan di settings.yaml!")

        # Tentukan URL RTSP (Argumen CLI > Environment > Settings)
        if rtsp_url:
            self.rtsp_url = rtsp_url
        elif os.environ.get("RTSP_URL"):
            self.rtsp_url = os.environ.get("RTSP_URL")
        elif os.environ.get(f"GATE_{self.gate_id}_RTSP_URL"):
            self.rtsp_url = os.environ.get(f"GATE_{self.gate_id}_RTSP_URL")
        elif self.gate_id == "A" and env.gate_a_rtsp_url:
            self.rtsp_url = env.gate_a_rtsp_url
        elif self.gate_id == "B" and env.gate_b_rtsp_url:
            self.rtsp_url = env.gate_b_rtsp_url
        else:
            self.rtsp_url = raw_settings.get("stream", {}).get("rtsp_url", "")

        # Tentukan URL Server Pusat
        self.server_url = (
            server_url
            or os.environ.get("SERVER_URL")
            or "http://localhost:8000"
        ).rstrip("/")

        # Parameter Tracking & Counting dari settings.yaml agar konsisten dengan server/dev
        tracking = raw_settings.get("tracking", {})
        self._min_hits = int(tracking.get("min_hits", 2))
        self.detect_every_n = max(1, int(tracking.get("detect_every_n", 2)))
        self.detector = VehicleDetector(backend=self.backend)
        self.tracker = SimpleTracker(
            max_disappeared=int(tracking.get("max_disappeared", 30)),
            max_distance=float(tracking.get("max_distance", 280)),
            min_hits=self._min_hits,
            lambda_consistency=float(tracking.get("lambda_consistency", 5.0)),
            association=str(tracking.get("association", "quadratic")),
            mahalanobis_gate=float(tracking.get("mahalanobis_gate", 9.4877)),
            iou_match_min=float(tracking.get("iou_match_min", 0.25)),
        )
        self.counter = LineCounter(
            line=self.gate_cfg.counting_line,
            entry_direction=self.gate_cfg.entry_direction,
            gate_id=self.gate_id,
            min_track_age=int(tracking.get("min_track_age", 1)),
            min_confidence=float(tracking.get("min_count_confidence", 0.05)),
            lane_divider=self.gate_cfg.lane_divider,
            inbound_side=self.gate_cfg.inbound_side,
            strict_lane_filter=bool(tracking.get("strict_lane_filter", False)),
        )

        # Konfigurasi Stream Hemat Kuota 4G & Dataset Photo Auto-Capture
        self.stream_fps = float(stream_fps if stream_fps is not None else env.edge_stream_max_fps)
        self.stream_jpeg_quality = int(
            min(95, max(30, stream_quality if stream_quality is not None else env.edge_stream_jpeg_quality))
        )
        ds_interval = float(
            dataset_interval_sec if dataset_interval_sec is not None else env.dataset_capture_interval_sec
        )
        ds_max_mb = float(dataset_max_mb if dataset_max_mb is not None else env.dataset_capture_max_mb)
        ds_hard = bool(
            dataset_hard_examples if dataset_hard_examples is not None else env.dataset_capture_hard_examples
        )
        self.dataset_capture = DatasetCaptureManager(
            output_dir=dataset_dir,
            gate_id=self.gate_id,
            interval_sec=ds_interval,
            max_mb=ds_max_mb,
            capture_hard_examples=ds_hard,
        )

        # Komponen Sinkronisasi Edge & Offline Buffer
        buffer_dir = Path("data")
        buffer_dir.mkdir(parents=True, exist_ok=True)
        self.buffer = EdgeBufferManager(db_path=buffer_dir / f"offline_buffer_{self.gate_id}.db")
        self.sync_client = EdgeSyncClient(
            server_url=self.server_url,
            gate_id=f"GERBANG_{self.gate_id}",
            buffer_manager=self.buffer,
        )

        # Akumulator data per interval & state frame
        self.counts_interval = {"motor": 0, "mobil": 0, "bus": 0, "truck": 0}
        self.last_sync_time = time.time()
        self.frame_count = 0
        self._total_frames = 0
        self.fps_meter = 0.0
        self.frame_width = 2560
        self.frame_height = 1440
        self.latest_detection_count = 0
        self.latest_track_count = 0
        self._last_detections: list[dict] = []
        self._last_stable_tracks: list = []

    def start(self) -> None:
        logger.info("=== Memulai Node Edge Sitinjau Lauik ===")
        logger.info("Gerbang        : %s (%s)", self.gate_id, self.gate_cfg.name)
        logger.info("RTSP Stream    : %s", _mask_rtsp_url(self.rtsp_url))
        logger.info("Server Pusat   : %s", self.server_url)
        logger.info("Interval Lapor : %d menit", self.interval_menit)
        logger.info("Backend Model  : %s", self.backend)

        if not self.detector.load():
            logger.error("Gagal memuat detector backend '%s'. Keluar.", self.backend)
            return

        if self.web_stream and self.stream_holder:
            start_edge_web_server(self.stream_holder, self.web_port, stream_fps=self.stream_fps)

        self.running = True
        self._setup_signals()
        self._start_heartbeat_worker()
        self._run_loop()

    def _start_heartbeat_worker(self) -> None:
        """Worker background periodik — mengirim heartbeat ke server pusat tiap 10 detik tanpa terhambat reconnect RTSP."""
        def _loop():
            while self.running:
                try:
                    active_backend = getattr(self.detector, "active_backend", self.backend)
                    counts_in_dict = (
                        dict(self.counter.state.total_in)
                        if isinstance(self.counter.state.total_in, dict)
                        else {"motor": 0, "mobil": int(self.counter.state.total_in), "bus": 0, "truck": 0}
                    )
                    counts_out_dict = (
                        dict(self.counter.state.total_out)
                        if isinstance(self.counter.state.total_out, dict)
                        else {"motor": 0, "mobil": int(self.counter.state.total_out), "bus": 0, "truck": 0}
                    )
                    in_count = sum(int(v) for v in counts_in_dict.values())
                    out_count = sum(int(v) for v in counts_out_dict.values())
                    buf_count = self.buffer.count()
                    res = self.sync_client.send_heartbeat(
                        backend=active_backend,
                        fps=round(self.fps_meter, 1),
                        total_in=in_count,
                        total_out=out_count,
                        counts_in=counts_in_dict,
                        counts_out=counts_out_dict,
                        buffer_count=buf_count,
                        frame_width=self.frame_width,
                        frame_height=self.frame_height,
                        detection_count=self.latest_detection_count,
                        track_count=self.latest_track_count,
                        camera_connected=self.camera_connected,
                        health=_collect_system_health(),
                    )
                    if res and buf_count > 0:
                        self.sync_client.flush_pending_buffer(batch_size=50)
                    cal = getattr(self.sync_client, "latest_calibration", None)
                    if isinstance(cal, dict):
                        changed = False
                        if "counting_line" in cal and cal["counting_line"] and cal["counting_line"] != self.counter.line:
                            self.counter.set_line(cal["counting_line"])
                            self.gate_cfg.counting_line = cal["counting_line"]
                            changed = True
                            logger.info("[EDGE CALIBRATION] Garis hitung disinkronkan dari server: %s", cal["counting_line"])
                        if "entry_direction" in cal and cal["entry_direction"] and cal["entry_direction"] != self.counter.entry_direction:
                            self.counter.set_entry_direction(cal["entry_direction"])
                            self.gate_cfg.entry_direction = cal["entry_direction"]
                            changed = True
                        if "lane_divider" in cal and cal["lane_divider"] and cal["lane_divider"] != self.counter.lane_divider:
                            self.counter.set_lane_divider(cal["lane_divider"])
                            self.gate_cfg.lane_divider = cal["lane_divider"]
                            changed = True
                        if "inbound_side" in cal and cal["inbound_side"] and cal["inbound_side"] != self.counter.inbound_side:
                            self.counter.set_inbound_side(cal["inbound_side"])
                            self.gate_cfg.inbound_side = cal["inbound_side"]
                            changed = True
                        if changed:
                            try:
                                persist_gate_calibration(
                                    gate_id=self.gate_id,
                                    counting_line=self.counter.line,
                                    entry_direction=self.counter.entry_direction,
                                    lane_divider=self.counter.lane_divider,
                                    inbound_side=self.counter.inbound_side,
                                )
                            except Exception as exc:
                                logger.warning("Gagal menyimpan kalibrasi lokal di edge: %s", exc)
                except Exception:
                    pass
                time.sleep(10.0)

        t = threading.Thread(target=_loop, daemon=True)
        t.start()

    def _setup_signals(self) -> None:
        def _handler(signum, frame):
            logger.info("Menerima sinyal terminasi (%s), menghentikan node edge...", signum)
            self.running = False

        signal.signal(signal.SIGINT, _handler)
        signal.signal(signal.SIGTERM, _handler)

    def _open_capture(self) -> cv2.VideoCapture:
        """Membuka koneksi RTSP dengan optimasi TCP transport, timeout anti-hang, dan peredaman log spam POC."""
        if self.rtsp_url and self.rtsp_url.startswith("rtsp://"):
            os.environ["OPENCV_FFMPEG_CAPTURE_OPTIONS"] = (
                "rtsp_transport;tcp|fflags;nobuffer|flags;low_delay|reorder_queue_size;5|max_delay;500000|analyzeduration;1000000|probesize;1000000|rw_timeout;10000000"
            )
            os.environ["OPENCV_LOG_LEVEL"] = "ERROR"
            os.environ["OPENCV_FFMPEG_LOGLEVEL"] = "8"
            try:
                cv2.setLogLevel(cv2.LOG_LEVEL_ERROR)
            except Exception:
                pass

        src = 0 if not self.rtsp_url else self.rtsp_url
        cap = cv2.VideoCapture(src, cv2.CAP_FFMPEG if isinstance(src, str) else cv2.CAP_ANY)
        cap.set(cv2.CAP_PROP_BUFFERSIZE, 1)
        cap.set(cv2.CAP_PROP_OPEN_TIMEOUT_MSEC, 10000)
        cap.set(cv2.CAP_PROP_READ_TIMEOUT_MSEC, 10000)
        return cap

    def _mark_stream_disconnected(self) -> None:
        self.camera_connected = False
        self.fps_meter = 0.0
        self.frame_count = 0
        if self.stream_holder:
            self.stream_holder.mark_disconnected(
                gate_id=self.gate_id,
                backend=getattr(self.detector, "active_backend", self.backend),
                counts_in=self.counter.state.total_in,
                counts_out=self.counter.state.total_out,
                buffer_count=self.buffer.count(),
            )

    def _process_frame(self, frame: np.ndarray, frame_idx: int) -> tuple[list[dict], list]:
        """Menjalankan inferensi/tracking dengan frame skip hold-box serta auto-capture dataset."""
        fh, fw = frame.shape[:2]
        self.frame_height = fh
        self.frame_width = fw

        should_infer = ((frame_idx - 1) % self.detect_every_n) == 0
        if should_infer:
            detections = self.detector.detect(frame)
            all_tracks = self.tracker.update(detections)
            stable_tracks = [
                t for t in all_tracks
                if t.age >= self._min_hits and getattr(t, "frames_since_seen", 0) == 0
            ]
            self._last_detections = detections
            self._last_stable_tracks = stable_tracks
            self.latest_detection_count = len(detections)
            self.latest_track_count = len(stable_tracks)

            events = self.counter.update(all_tracks)
            for event in events:
                cls = event.class_name.lower()
                if cls == "motor":
                    self.counts_interval["motor"] += 1
                elif cls in ("mobil", "car"):
                    self.counts_interval["mobil"] += 1
                elif cls == "bus":
                    self.counts_interval["bus"] += 1
                elif cls in ("truck", "truk"):
                    self.counts_interval["truck"] += 1

            self.dataset_capture.maybe_capture(frame, detections=detections)
        else:
            detections = self._last_detections
            stable_tracks = self._last_stable_tracks

        return detections, stable_tracks

    def _run_loop(self) -> None:
        base_reconnect_delay = 3.0
        reconnect_delay = base_reconnect_delay
        max_reconnect_delay = 30.0
        while self.running:
            logger.info("Mencoba membuka RTSP feed: %s...", _mask_rtsp_url(self.rtsp_url))
            cap = self._open_capture()

            if not cap.isOpened():
                self._mark_stream_disconnected()
                logger.warning("Gagal koneksi kamera. Coba lagi dalam %.1f detik...", reconnect_delay)
                time.sleep(reconnect_delay)
                reconnect_delay = min(max_reconnect_delay, reconnect_delay * 2.0)
                continue

            reconnect_delay = base_reconnect_delay
            self.camera_connected = True
            logger.info("Koneksi kamera aktif! Menstabilkan decoder stream...")
            # Buang beberapa frame awal agar paket I-frame (SPS/PPS) sinkron dan tidak menimbulkan artefak POC
            for _ in range(3):
                cap.grab()

            logger.info("Decoder stabil! Memulai pemrosesan deteksi video...")
            prev_time = time.time()

            while self.running:
                ret, frame = cap.read()
                if not ret or frame is None:
                    logger.warning("Stream terputus atau frame kosong. Memulai rekoneksi...")
                    break

                self.frame_count += 1
                self._total_frames += 1
                now = time.time()
                dt = now - prev_time
                if dt >= 1.0:
                    self.fps_meter = self.frame_count / dt
                    self.frame_count = 0
                    prev_time = now

                # 1-3. Deteksi (dengan Frame Skip), Tracking, Counting, & Dataset Auto-Capture
                detections, tracks = self._process_frame(frame, self._total_frames)

                # 4. Periodik Lapor ke Server Pusat
                elapsed = now - self.last_sync_time
                if elapsed >= (self.interval_menit * 60):
                    self._dispatch_interval_report()
                    self.last_sync_time = now

                # 6. Visualisasi & Web Stream MJPEG
                if self.stream_holder or self.preview:
                    annotated = annotate_frame(
                        frame=frame,
                        line=self.gate_cfg.counting_line,
                        tracks=tracks,
                        detections=detections,
                        gate_id=self.gate_id,
                        inference_fps=self.fps_meter,
                        counts_in=self.counter.state.total_in,
                        counts_out=self.counter.state.total_out,
                        lane_divider=self.gate_cfg.lane_divider,
                        inbound_side=self.gate_cfg.inbound_side,
                        draw_lines=False,
                    )
                    if self.stream_holder:
                        # Encode JPEG secara on-demand: hemat CPU & cegah stutter saat hanya 1 halaman aktif
                        want_clean = self.stream_holder.has_viewer("clean")
                        want_dev = self.stream_holder.has_viewer("dev")
                        now_enc = time.monotonic()
                        need_snapshot_fallback = (
                            not want_clean
                            and not want_dev
                            and (now_enc - getattr(self, "_last_snapshot_encode_ts", 0.0)) >= 1.0
                        )

                        sh, sw = frame.shape[:2]
                        max_w = 960
                        jpeg_params = [int(cv2.IMWRITE_JPEG_QUALITY), self.stream_jpeg_quality]

                        clean_payload: bytes | None = None
                        if want_clean or need_snapshot_fallback:
                            clean_frame = frame
                            if sw > max_w:
                                scale = max_w / sw
                                clean_frame = cv2.resize(
                                    clean_frame, (max_w, int(sh * scale)), interpolation=cv2.INTER_LINEAR
                                )
                            ret_clean, clean_bytes = cv2.imencode(".jpg", clean_frame, jpeg_params)
                            if ret_clean:
                                clean_payload = clean_bytes.tobytes()
                                if need_snapshot_fallback:
                                    self._last_snapshot_encode_ts = now_enc

                        dev_payload: bytes | None = None
                        if want_dev:
                            stream_frame = annotated
                            if sw > max_w:
                                scale = max_w / sw
                                stream_frame = cv2.resize(
                                    stream_frame, (max_w, int(sh * scale)), interpolation=cv2.INTER_LINEAR
                                )
                            ret_enc, dev_bytes = cv2.imencode(".jpg", stream_frame, jpeg_params)
                            if ret_enc:
                                dev_payload = dev_bytes.tobytes()

                        self.stream_holder.update(
                            annotated_jpeg=dev_payload,
                            metadata={
                                "gate": self.gate_id,
                                "backend": getattr(self.detector, "active_backend", self.backend),
                                "fps": round(self.fps_meter, 1),
                                "camera_connected": True,
                                "counts_in": self.counter.state.total_in,
                                "counts_out": self.counter.state.total_out,
                                "buffer_count": self.buffer.count(),
                            },
                            clean_jpeg=clean_payload,
                        )
                    if self.preview:
                        cv2.imshow("Sitinjau Laut - Edge Preview", annotated)
                        if cv2.waitKey(1) & 0xFF == ord("q"):
                            self.running = False
                            break

            cap.release()
            self._mark_stream_disconnected()
            if self.preview:
                cv2.destroyAllWindows()
            if self.running:
                time.sleep(reconnect_delay)

        # Kirim sisa akumulasi sebelum keluar
        self._dispatch_interval_report()
        if hasattr(self.detector, "close"):
            self.detector.close()
        logger.info("Node Edge berhenti dengan aman.")

    def _dispatch_interval_report(self) -> None:
        """Mengirimkan akumulasi hitungan ke server pusat atau menyimpan ke offline buffer."""
        total = sum(self.counts_interval.values())
        if total == 0:
            logger.info("[DISPATCH] Tidak ada kendaraan dalam %d menit terakhir, melewati pengiriman kosong.", self.interval_menit)
            return
        logger.info(
            "[DISPATCH] Mengirim akumulasi %d menit (Total %d unit): %s",
            self.interval_menit,
            total,
            self.counts_interval,
        )

        arah = "MENANJAK" if self.gate_cfg.direction == "A_to_B" else "MENURUN"
        ts = datetime.now().isoformat()

        self.sync_client.send_or_buffer(
            arah=arah,
            timestamp=ts,
            motor=self.counts_interval["motor"],
            mobil=self.counts_interval["mobil"],
            bus=self.counts_interval["bus"],
            truk=self.counts_interval["truck"],
            interval_menit=self.interval_menit,
        )

        # Reset akumulator interval
        self.counts_interval = {"motor": 0, "mobil": 0, "bus": 0, "truck": 0}


def main():
    parser = argparse.ArgumentParser(description="Edge Runner Sistem Monitoring Sitinjau Lauik")

    env_gate = os.environ.get("GATE_ID", "A").upper()
    default_gate = env_gate if env_gate in ("A", "B") else "A"
    parser.add_argument("--gate", choices=["A", "B"], default=default_gate, help="Pilihan gerbang (A atau B)")

    parser.add_argument("--rtsp-url", type=str, default=None, help="Override URL RTSP stream CCTV")

    default_server = os.environ.get("SERVER_URL", "http://localhost:8000")
    parser.add_argument("--server-url", type=str, default=default_server, help="Alamat Server Pusat")

    parser.add_argument("--interval", type=int, default=5, help="Interval pengiriman laporan dalam menit (default 5)")

    env_backend = os.environ.get("DETECTION_BACKEND", "auto").lower()
    default_backend = env_backend if env_backend in ("auto", "hailo", "ultralytics") else "auto"
    parser.add_argument("--backend", choices=["auto", "hailo", "ultralytics"], default=default_backend, help="Backend detektor")

    parser.add_argument("--preview", action="store_true", help="Buka jendela visualisasi (debug onsite)")
    parser.add_argument("--web-stream", action="store_true", help="Aktifkan web streaming server MJPEG di port 8080 (http://<ip-rpi>:8080)")
    parser.add_argument("--web-port", type=int, default=8080, help="Port untuk web streaming server MJPEG (default 8080)")
    parser.add_argument("--dataset-interval", type=float, default=None, help="Interval capture foto dataset otomatis dalam detik (0 = nonaktif)")
    parser.add_argument("--dataset-max-mb", type=float, default=None, help="Batas kuota folder foto dataset dalam MB (default 4096)")
    parser.add_argument("--dataset-hard-examples", action="store_true", help="Simpan foto tambahan saat deteksi ber-confidence rendah")
    parser.add_argument("--stream-fps", type=float, default=None, help="Batas FPS MJPEG web stream (hemat kuota 4G)")
    parser.add_argument("--stream-quality", type=int, default=None, help="Kualitas JPEG MJPEG web stream (30-95)")

    args = parser.parse_args()
    ensure_directories()

    runner = SitinjauEdgeRunner(
        gate_id=args.gate,
        rtsp_url=args.rtsp_url,
        server_url=args.server_url,
        interval_menit=args.interval,
        backend=args.backend,
        preview=args.preview,
        web_stream=args.web_stream,
        web_port=args.web_port,
        dataset_interval_sec=args.dataset_interval,
        dataset_max_mb=args.dataset_max_mb,
        dataset_hard_examples=True if args.dataset_hard_examples else None,
        stream_fps=args.stream_fps,
        stream_quality=args.stream_quality,
    )
    runner.start()


if __name__ == "__main__":
    main()

"""Klien sinkronisasi data edge ke server pusat dengan failover offline buffer."""

from __future__ import annotations

import logging
import uuid
from typing import Any
import requests

from src.edge.buffer import EdgeBufferManager

logger = logging.getLogger(__name__)


class EdgeSyncClient:
    """Klien pengirim data lalu lintas dari Edge Node (RPi 5) ke Server Pusat FastAPI."""

    def __init__(
        self,
        server_url: str,
        gate_id: str,
        buffer_manager: EdgeBufferManager | None = None,
        timeout_sec: float = 5.0,
    ):
        self.server_url = server_url.rstrip("/")
        self.gate_id = gate_id
        self.buffer = buffer_manager or EdgeBufferManager()
        self.timeout_sec = timeout_sec
        self.latest_calibration: dict[str, Any] | None = None

    def send_heartbeat(
        self,
        backend: str,
        fps: float,
        total_in: int = 0,
        total_out: int = 0,
        counts_in: dict[str, int] | None = None,
        counts_out: dict[str, int] | None = None,
        buffer_count: int = 0,
        frame_width: int = 2560,
        frame_height: int = 1440,
        detection_count: int = 0,
        track_count: int = 0,
        camera_connected: bool | None = None,
        health: dict[str, Any] | None = None,
    ) -> bool:
        """Kirim sinyal heartbeat ringan ke server pusat termasuk breakdown kelas & status kamera."""
        payload = {
            "gate_id": self.gate_id,
            "backend": backend,
            "fps": fps,
            "total_in": total_in,
            "total_out": total_out,
            "counts_in": counts_in or {},
            "counts_out": counts_out or {},
            "buffer_count": buffer_count,
            "frame_width": frame_width,
            "frame_height": frame_height,
            "detection_count": detection_count,
            "track_count": track_count,
        }
        if camera_connected is not None:
            payload["camera_connected"] = camera_connected
        if health is not None:
            payload["health"] = health
        endpoint = f"{self.server_url}/api/edge/heartbeat"
        try:
            resp = requests.post(endpoint, json=payload, timeout=2.0)
            if resp.status_code == 200:
                try:
                    data = resp.json()
                    if isinstance(data, dict):
                        cal = data.get("calibration")
                        if isinstance(cal, dict):
                            self.latest_calibration = cal
                except Exception:
                    pass
                return True
            return False
        except Exception:
            return False

    def send_or_buffer(
        self,
        arah: str,
        timestamp: str,
        motor: int,
        mobil: int,
        bus: int,
        truk: int,
        interval_menit: int = 5,
        batch_id: str | None = None,
    ) -> bool:
        """
        Kirim data ke server pusat. Jika koneksi gagal, simpan ke antrean offline buffer
        (lewati enqueue jika seluruh hitungan 0 agar buffer tidak penuh baris kosong).
        """
        total = int(motor) + int(mobil) + int(bus) + int(truk)
        bid = batch_id or str(uuid.uuid4())
        payload = {
            "gate_id": self.gate_id,
            "arah": arah,
            "timestamp": timestamp,
            "motor": motor,
            "mobil": mobil,
            "bus": bus,
            "truk": truk,
            "interval_menit": interval_menit,
            "is_replay": False,
            "batch_id": bid,
        }

        endpoint = f"{self.server_url}/api/lapor-lalin"
        try:
            resp = requests.post(endpoint, json=payload, timeout=self.timeout_sec)
            if resp.status_code == 200:
                logger.info("[SYNC SUKSES] Data %s terkirim ke server pusat: %s", self.gate_id, resp.json())
                # Otomatis kuras data lama jika ada
                self.flush_pending_buffer()
                return True
            else:
                logger.warning("[SYNC GAGAL] Status code: %d, isi: %s", resp.status_code, resp.text)
                if total > 0:
                    self.buffer.enqueue(
                        gate_id=self.gate_id,
                        arah=arah,
                        timestamp=timestamp,
                        motor=motor,
                        mobil=mobil,
                        bus=bus,
                        truk=truk,
                        interval_menit=interval_menit,
                        batch_id=bid,
                    )
                return False
        except Exception as e:
            logger.warning("[OFFLINE] Gangguan koneksi ke %s: %s.", endpoint, e)
            if total > 0:
                self.buffer.enqueue(
                    gate_id=self.gate_id,
                    arah=arah,
                    timestamp=timestamp,
                    motor=motor,
                    mobil=mobil,
                    bus=bus,
                    truk=truk,
                    interval_menit=interval_menit,
                    batch_id=bid,
                )
            else:
                logger.info("[BUFFER SKIP] Melewati enqueue rekaman kosong (0 kendaraan).")
            return False

    def flush_pending_buffer(self, batch_size: int = 50) -> int:
        """
        Mengirimkan rekaman offline yang tertunda secara berurutan saat internet kembali online.
        """
        pending = self.buffer.peek(limit=batch_size)
        if not pending:
            return 0

        logger.info("[BUFFER FLUSH] Memproses %d rekaman tertunda...", len(pending))
        endpoint = f"{self.server_url}/api/lapor-lalin"
        success_ids: list[int] = []

        for record in pending:
            total = int(record["motor"]) + int(record["mobil"]) + int(record["bus"]) + int(record["truk"])
            if total <= 0:
                # Bersihkan baris kosong lama tanpa membuang bandwidth
                success_ids.append(record["id"])
                continue
            bid = record.get("batch_id") or f"{record['gate_id']}:{record['arah']}:{record['timestamp']}"
            payload = {
                "gate_id": record["gate_id"],
                "arah": record["arah"],
                "timestamp": record["timestamp"],
                "motor": record["motor"],
                "mobil": record["mobil"],
                "bus": record["bus"],
                "truk": record["truk"],
                "interval_menit": record["interval_menit"],
                "is_replay": True,
                "batch_id": bid,
            }
            try:
                resp = requests.post(endpoint, json=payload, timeout=self.timeout_sec)
                if resp.status_code == 200:
                    success_ids.append(record["id"])
                else:
                    logger.warning("[BUFFER FLUSH] Gagal kirim ID %d: %s", record["id"], resp.status_code)
                    self.buffer.increment_retry([record["id"]])
                    break
            except Exception as e:
                logger.warning("[BUFFER FLUSH] Koneksi terputus saat flush ID %d: %s", record["id"], e)
                self.buffer.increment_retry([record["id"]])
                break

        if success_ids:
            self.buffer.dequeue(success_ids)
            logger.info("[BUFFER FLUSH] Berhasil sinkronisasi %d rekaman lama!", len(success_ids))

        return len(success_ids)

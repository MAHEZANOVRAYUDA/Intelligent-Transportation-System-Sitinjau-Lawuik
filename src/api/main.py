"""FastAPI application entry point."""

from __future__ import annotations

import asyncio
import logging
import time
import psutil
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path
from urllib.parse import urlparse

from typing import Any

import httpx

from fastapi import FastAPI, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import HTMLResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from src.api import state
from src.api.routes.dev import router as dev_router
from src.capture.stream_manager import RTSPStreamManager
from src.config import ensure_directories, get_gate_config, get_settings, get_stream_config
from src.storage.database import (
    clear_all_records,
    get_recent_snapshots,
    get_today_crossings,
    has_edge_batch,
    init_db,
    record_edge_batch,
    save_crossing,
    save_crossings_bulk,
)
from src.worker.detection_worker import DetectionWorker

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger(__name__)

ROOT_DIR = Path(__file__).resolve().parent.parent.parent


def _on_monitoring_update(data: dict) -> None:
    try:
        loop = asyncio.get_event_loop()
        if loop.is_running():
            asyncio.run_coroutine_threadsafe(state.broadcaster.broadcast(data), loop)
    except RuntimeError:
        state.broadcaster.set_latest(data)


def _on_debug_update(gate_id: str, data: dict) -> None:
    try:
        loop = asyncio.get_event_loop()
        if loop.is_running():
            asyncio.run_coroutine_threadsafe(state.debug_broadcaster.broadcast(gate_id, data), loop)
    except RuntimeError:
        pass


def _is_gate_edge(gate_id: str, env: Any) -> bool:
    gid = gate_id.upper()
    mode = getattr(env, f"gate_{gid.lower()}_mode", "auto").lower()
    edge_url = getattr(env, f"gate_{gid.lower()}_edge_url", "")
    node_status = state.edge_nodes.get(gid, {}).get("status")
    return mode == "edge" or bool(edge_url) or (node_status == "online")


def _process_edge_vehicle_deltas(gate_id: str, new_in: dict[str, int], new_out: dict[str, int]) -> None:
    """
    Memproses delta pertambahan kendaraan dari Edge Node secara inkremental & bulk.
    Mencegah banjir duplikat & freeze event loop saat server baru restart dan menerima
    counter kumulatif besar dari edge node yang sudah hidup berjam-jam/berhari-hari.
    """
    gid = gate_id.upper().replace("GERBANG_", "")
    if gid not in state.edge_nodes:
        return

    node = state.edge_nodes[gid]
    directions = [
        ("in", new_in, "last_processed_in"),
        ("out", new_out, "last_processed_out"),
    ]

    # Hitung total lonjakan kumulatif untuk deteksi baseline saat server baru restart
    total_delta = 0
    for _, new_counts, last_key in directions:
        last_counts = node.setdefault(last_key, {"motor": 0, "mobil": 0, "bus": 0, "truck": 0})
        for cls in ("motor", "mobil", "bus", "truck"):
            try:
                new_val = int(new_counts.get(cls, 0))
            except (ValueError, TypeError):
                new_val = 0
            old_val = int(last_counts.get(cls, 0))
            if new_val > old_val:
                total_delta += (new_val - old_val)

    is_initialized = bool(node.get("delta_initialized", False))
    if (not is_initialized and total_delta > 100) or total_delta > 500:
        for _, new_counts, last_key in directions:
            last_counts = node.setdefault(last_key, {"motor": 0, "mobil": 0, "bus": 0, "truck": 0})
            for cls in ("motor", "mobil", "bus", "truck"):
                try:
                    last_counts[cls] = int(new_counts.get(cls, 0))
                except (ValueError, TypeError):
                    last_counts[cls] = 0
        node["delta_initialized"] = True
        logger.warning(
            "[DELTA BASELINE] Gate %s: lonjakan kumulatif %d unit dijadikan baseline (mencegah duplikasi/freeze; histori masuk via offline buffer replay).",
            gid,
            total_delta,
        )
        return

    bulk_items: list[dict] = []
    for dir_name, new_counts, last_key in directions:
        last_counts = node.setdefault(last_key, {"motor": 0, "mobil": 0, "bus": 0, "truck": 0})
        for cls in ("motor", "mobil", "bus", "truck"):
            raw_new = new_counts.get(cls, 0)
            try:
                new_val = int(raw_new)
            except (ValueError, TypeError):
                new_val = 0

            old_val = int(last_counts.get(cls, 0))
            if new_val < old_val:
                # Reset onsite / restart edge runner
                last_counts[cls] = new_val
                continue

            delta = new_val - old_val
            if delta > 0:
                for _ in range(delta):
                    bulk_items.append({
                        "gate_id": gid,
                        "direction": dir_name,
                        "class_name": cls,
                        "confidence": 0.88,
                        "track_id": None,
                    })
                    if dir_name == "in":
                        direction_flow = "menanjak" if gid == "A" else "menurun"
                        state.occupancy_manager.register_entry(cls, gate=gid, direction=direction_flow)
                    else:
                        direction_flow = "menurun" if gid == "A" else "menanjak"
                        state.occupancy_manager.register_exit(cls, gate=gid, direction=direction_flow)

                last_counts[cls] = new_val

    if bulk_items:
        save_crossings_bulk(bulk_items)
    node["delta_initialized"] = True


@asynccontextmanager
async def lifespan(app: FastAPI):
    ensure_directories()
    init_db()

    raw, env = get_settings()

    is_edge_a = getattr(env, "gate_a_mode", "auto").lower() == "edge"
    if env.gate_a_rtsp_url and not is_edge_a:
        state.stream_registry.register(
            RTSPStreamManager(rtsp_url=env.gate_a_rtsp_url, gate_id="A")
        )
    elif is_edge_a:
        logger.info("Gerbang A dikonfigurasi sebagai EDGE NODE (Raspberry Pi 5) — Worker deteksi lokal laptop untuk Gerbang A dinonaktifkan.")

    is_edge_b = getattr(env, "gate_b_mode", "auto").lower() == "edge"
    if env.gate_b_rtsp_url and not is_edge_b:
        state.stream_registry.register(
            RTSPStreamManager(rtsp_url=env.gate_b_rtsp_url, gate_id="B")
        )
    elif is_edge_b:
        logger.info("Gerbang B dikonfigurasi sebagai EDGE NODE (Raspberry Pi 5) — Worker deteksi lokal laptop untuk Gerbang B dinonaktifkan.")

    state.stream_registry.start_all()

    state.detection_worker = DetectionWorker(
        stream_registry=state.stream_registry,
        occupancy=state.occupancy_manager,
        on_update=_on_monitoring_update,
        on_debug_update=_on_debug_update,
    )
    state.detection_worker.start()
    is_dual_gate = bool(env.gate_b_rtsp_url) or _is_gate_edge("B", env)
    state.occupancy_manager.set_dual_gate_mode(is_dual_gate)

    async def periodic_broadcast():
        while True:
            snap = await asyncio.to_thread(_build_current_snapshot)
            await state.broadcaster.broadcast(snap)
            await asyncio.sleep(1)

    async def poll_configured_edge_nodes():
        """Poll aktif ke /api/status pada GATE_*_EDGE_URL sebagai failover jika heartbeat inbound terblokir firewall."""
        timeout = httpx.Timeout(connect=2.0, read=3.0, write=2.0, pool=2.0)
        async with httpx.AsyncClient(timeout=timeout) as client:
            while True:
                try:
                    _, cur_env = get_settings()
                    now = time.time()
                    for gid in ("A", "B"):
                        configured_url = getattr(cur_env, f"gate_{gid.lower()}_edge_url", "").strip()
                        if not configured_url:
                            continue
                        node = state.edge_nodes.get(gid)
                        if node is None:
                            continue
                        # Jika heartbeat langsung dari RPi baru saja masuk (<12 dtk), tidak perlu polling ganda
                        last_hb = node.get("last_heartbeat") or 0.0
                        if (now - last_hb) <= 12.0:
                            continue
                        try:
                            status_url = f"{configured_url.rstrip('/')}/api/status"
                            resp = await client.get(status_url)
                            if resp.status_code == 200:
                                remote = resp.json()
                                in_dict = remote.get("counts_in") if isinstance(remote.get("counts_in"), dict) else {}
                                out_dict = remote.get("counts_out") if isinstance(remote.get("counts_out"), dict) else {}
                                clean_in = {c: int(in_dict.get(c, 0)) for c in ("motor", "mobil", "bus", "truck")}
                                clean_out = {c: int(out_dict.get(c, 0)) for c in ("motor", "mobil", "bus", "truck")}
                                await asyncio.to_thread(_process_edge_vehicle_deltas, gid, clean_in, clean_out)
                                parsed = urlparse(configured_url)
                                node.update({
                                    "status": "online",
                                    "last_seen": time.time(),
                                    "backend": remote.get("backend") or node.get("backend") or "Hailo-8L",
                                    "fps": round(float(remote.get("fps", 0.0)), 1),
                                    "camera_connected": remote.get("camera_connected"),
                                    "buffer_count": int(remote.get("buffer_count", 0)),
                                    "counts": {"in": sum(clean_in.values()), "out": sum(clean_out.values())},
                                    "counts_in": clean_in,
                                    "counts_out": clean_out,
                                    "ip": parsed.hostname or node.get("ip"),
                                })
                        except Exception:
                            pass
                except Exception as exc:
                    logger.debug("Edge status poller error: %s", exc)
                await asyncio.sleep(3)

    task = asyncio.create_task(periodic_broadcast())
    edge_poll_task = asyncio.create_task(poll_configured_edge_nodes())

    logger.info("Sitinjau Laut monitoring system started")
    yield

    task.cancel()
    edge_poll_task.cancel()
    if state.detection_worker:
        state.detection_worker.stop()
    state.stream_registry.stop_all()
    logger.info("System shutdown complete")


app = FastAPI(
    title="Sitinjau Laut Traffic Monitoring",
    description="Sistem monitoring lalu lintas Jalan Sitinjau Laut — Dishub Sumbar",
    version="0.1.0",
    lifespan=lifespan,
)

class SmartGZipMiddleware:
    """Mengompresi aset web & JSON dengan GZip namun melewati live MJPEG stream agar zero-buffering."""

    def __init__(self, app, minimum_size: int = 1000, compresslevel: int = 6):
        self.app = app
        self._gzip = GZipMiddleware(app, minimum_size=minimum_size, compresslevel=compresslevel)

    async def __call__(self, scope, receive, send):
        if scope.get("type") == "http":
            path = scope.get("path", "")
            if path.startswith("/api/stream/") or path.startswith("/api/dev/stream/"):
                await self.app(scope, receive, send)
                return
        await self._gzip(scope, receive, send)


raw_cfg, _ = get_settings()
app.add_middleware(
    CORSMiddleware,
    allow_origins=raw_cfg.get("api", {}).get("cors_origins", ["*"]),
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)
app.add_middleware(SmartGZipMiddleware, minimum_size=1000, compresslevel=6)

app.include_router(dev_router)

static_dir = ROOT_DIR / "static"
if static_dir.exists():
    app.mount("/static", StaticFiles(directory=str(static_dir)), name="static")


@app.get("/", response_class=HTMLResponse)
async def dashboard():
    index = ROOT_DIR / "static" / "dashboard" / "index.html"
    if index.exists():
        response = HTMLResponse(index.read_text(encoding="utf-8"))
        response.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
        response.headers["Pragma"] = "no-cache"
        response.headers["Expires"] = "0"
        return response
    return HTMLResponse("<h1>Sitinjau Laut Monitoring</h1><p>Dashboard belum tersedia.</p>")


@app.get("/gerbang", response_class=HTMLResponse)
@app.get("/kamera", response_class=HTMLResponse)
async def gerbang_dashboard():
    gerbang_file = ROOT_DIR / "static" / "dashboard" / "gerbang.html"
    if gerbang_file.exists():
        response = HTMLResponse(gerbang_file.read_text(encoding="utf-8"))
        response.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
        response.headers["Pragma"] = "no-cache"
        response.headers["Expires"] = "0"
        return response
    return HTMLResponse("<h1>Kamera Gerbang</h1><p>File belum tersedia.</p>")


@app.get("/dev", response_class=HTMLResponse)
async def dev_dashboard():
    index = ROOT_DIR / "static" / "dev" / "index.html"
    if index.exists():
        response = HTMLResponse(index.read_text(encoding="utf-8"))
        response.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
        response.headers["Pragma"] = "no-cache"
        response.headers["Expires"] = "0"
        return response
    return HTMLResponse("<h1>Dev Dashboard</h1><p>File belum tersedia.</p>")


def get_edge_nodes_status() -> dict:
    now = time.time()
    result = {}
    for gid, node in state.edge_nodes.items():
        last = node.get("last_seen")
        # Berikan batas toleransi 120 detik untuk stabilitas komunikasi wireless/edge
        is_online = (last is not None) and ((now - last) <= 120.0)
        result[gid] = {
            **node,
            "status": "online" if is_online else "offline",
            "seconds_since_last_seen": round(now - last, 1) if last else None,
        }
    return result


def _build_current_snapshot() -> dict:
    snap = state.occupancy_manager.snapshot_to_dict()
    if state.detection_worker:
        snap["gate_counts"] = state.detection_worker.get_counter_stats()
        snap["live_class_counts"] = state.detection_worker.get_live_class_counts()
    else:
        snap["gate_counts"] = {}
        snap["live_class_counts"] = {}
    snap["today_crossings"] = get_today_crossings()
    snap["streams"] = state.stream_registry.get_status_dict()
    snap["edge_nodes"] = get_edge_nodes_status()

    # Sinkronisasi status stream Gerbang A & B dari Edge Node jika mode edge aktif
    _, env = get_settings()
    for gid in ("A", "B"):
        if _is_gate_edge(gid, env):
            edge_info = snap["edge_nodes"].get(gid, {})
            is_edge_online = edge_info.get("status") == "online"
            edge_fps = float(edge_info.get("fps") or 0.0)
            cam_ok = edge_info.get("camera_connected")
            is_stream_live = is_edge_online and (
                cam_ok if isinstance(cam_ok, bool) else (edge_fps > 0.0)
            )
            if is_stream_live:
                stream_state = "live"
                err_msg = None
            elif is_edge_online:
                stream_state = "reconnecting"
                err_msg = f"Edge Node Gerbang {gid} online, tetapi kamera RTSP terputus (0.0 FPS)"
            else:
                stream_state = "offline"
                err_msg = f"Edge Node Gerbang {gid} Offline"

            snap["streams"][gid] = {
                "gate_id": gid,
                "state": stream_state,
                "configured": True,
                "fps": edge_fps,
                "is_live": is_stream_live,
                "width": edge_info.get("frame_width", 2560),
                "height": edge_info.get("frame_height", 1440),
                "error_message": err_msg,
            }
            edge_in = edge_info.get("counts_in", {"motor": 0, "mobil": 0, "bus": 0, "truck": 0})
            edge_out = edge_info.get("counts_out", {"motor": 0, "mobil": 0, "bus": 0, "truck": 0})
            snap["gate_counts"][gid] = {
                "in": edge_in,
                "out": edge_out,
            }
    try:
        snap["hardware"] = {
            "cpu_percent": psutil.cpu_percent(interval=None),
            "ram_percent": psutil.virtual_memory().percent,
        }
    except Exception:
        snap["hardware"] = {"cpu_percent": 0.0, "ram_percent": 0.0}
    return snap


@app.get("/api/health")
async def health():
    return {
        "status": "ok",
        "streams": state.stream_registry.get_status_dict(),
    }


@app.get("/api/monitoring/current")
async def current_monitoring():
    return _build_current_snapshot()


@app.get("/api/monitoring/history")
async def monitoring_history(limit: int = 60):
    return {"snapshots": get_recent_snapshots(limit)}


@app.post("/api/monitoring/reset")
async def reset_monitoring():
    """Kosongkan database dan hitungan runtime (koridor, IN/OUT sesi)."""
    deleted = clear_all_records()
    if state.detection_worker:
        state.detection_worker.reset_runtime()
    else:
        state.occupancy_manager.reset()
    logger.info("Data monitoring direset: %s", deleted)
    snap = _build_current_snapshot()
    await state.broadcaster.broadcast(snap)
    return {"ok": True, "deleted": deleted, "snapshot": snap}


@app.get("/api/road/info")
async def road_info():
    raw, _ = get_settings()
    return {
        "name": "Jalan Sitinjau Laut (Gerbang A → B)",
        "length_km": raw["road"]["length_km"],
        "capacity_meter_lajur": raw["road"]["total_capacity_meter_lajur"],
        "thresholds": raw["traffic_status"],
        "vehicles": raw["vehicles"],
        "gates": {
            gid: get_gate_config(gid).model_dump() if get_gate_config(gid) else None
            for gid in ["A", "B"]
        },
    }


async def _mjpeg_generator(gate_id: str):
    """Generator MJPEG stream — frame bersih tanpa bounding box."""
    cfg = get_stream_config()
    stream = state.stream_registry.get(gate_id)
    if stream is None:
        return

    boundary = b"frame"
    interval = 1.0 / max(cfg.fps, 1)

    while True:
        jpeg = stream.get_frame_for_stream(cfg.output_width, cfg.output_height)
        if jpeg:
            yield (
                b"--" + boundary + b"\r\n"
                b"Content-Type: image/jpeg\r\n"
                b"Content-Length: " + str(len(jpeg)).encode() + b"\r\n\r\n"
                + jpeg + b"\r\n"
            )
        await asyncio.sleep(interval)


async def _raw_edge_upstream(gate_id: str, endpoint: str = "/stream"):
    """Koneksi tunggal upstream MJPEG langsung dari unit Edge Node (Raspberry Pi 5)."""
    gate_id = gate_id.upper()
    _, env = get_settings()
    stream_timeout = httpx.Timeout(connect=5.0, read=15.0, write=5.0, pool=5.0)

    while True:
        node_info = state.edge_nodes.get(gate_id, {})
        edge_status = get_edge_nodes_status().get(gate_id, {})
        is_online = edge_status.get("status") == "online"
        configured_url = getattr(env, f"gate_{gate_id.lower()}_edge_url", "").strip()
        edge_ip = configured_url or (
            f"http://{node_info.get('ip')}:8080" if node_info.get("ip") else ""
        )

        if (is_online or configured_url) and edge_ip:
            try:
                clean_ep = endpoint if endpoint.startswith("/") else f"/{endpoint}"
                stream_url = f"{edge_ip.rstrip('/')}{clean_ep}"
                async with httpx.AsyncClient(timeout=stream_timeout) as client:
                    async with client.stream("GET", stream_url) as resp:
                        if resp.status_code == 200:
                            async for chunk in resp.aiter_bytes(chunk_size=65536):
                                yield chunk
                                state.edge_nodes[gate_id]["last_seen"] = time.time()
                                state.edge_nodes[gate_id]["status"] = "online"
                        elif resp.status_code == 404 and clean_ep != "/stream":
                            async with client.stream("GET", f"{edge_ip.rstrip('/')}/stream") as resp_fb:
                                if resp_fb.status_code == 200:
                                    async for chunk in resp_fb.aiter_bytes(chunk_size=65536):
                                        yield chunk
                                        state.edge_nodes[gate_id]["last_seen"] = time.time()
                                        state.edge_nodes[gate_id]["status"] = "online"
            except Exception as exc:
                logger.warning("Proxy stream Edge Gerbang %s (%s) terputus: %s", gate_id, edge_ip, exc)

        await asyncio.sleep(0.5)


class EdgeStreamFanout:
    """
    Broadcaster MJPEG 1-ke-N di Server Pusat:
    1 koneksi upstream ke Raspberry Pi di-fan-out (zero re-encode) ke seluruh browser penonton.
    Hemat kuota 4G & CPU Pi saat banyak viewer membuka dashboard bersamaan.
    """

    def __init__(self, upstream_factory=None, queue_size: int = 8):
        self._upstream_factory = upstream_factory or _raw_edge_upstream
        self._queue_size = max(2, int(queue_size))
        self._subscribers: dict[tuple[str, str], set[asyncio.Queue[bytes | None]]] = {}
        self._tasks: dict[tuple[str, str], asyncio.Task] = {}

    async def _pump(self, key: tuple[str, str]) -> None:
        gate_id, endpoint = key
        try:
            async for chunk in self._upstream_factory(gate_id, endpoint):
                subs = list(self._subscribers.get(key, ()))
                if not subs:
                    break
                for q in subs:
                    if q.full():
                        try:
                            q.get_nowait()
                        except asyncio.QueueEmpty:
                            pass
                    try:
                        q.put_nowait(chunk)
                    except asyncio.QueueFull:
                        pass
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.debug("Fan-out stream %s berakhir: %s", key, exc)
        finally:
            for q in list(self._subscribers.get(key, ())):
                try:
                    q.put_nowait(None)
                except asyncio.QueueFull:
                    pass
            self._tasks.pop(key, None)

    async def subscribe(self, gate_id: str, endpoint: str = "/stream"):
        key = (gate_id.upper(), endpoint if endpoint.startswith("/") else f"/{endpoint}")
        q: asyncio.Queue[bytes | None] = asyncio.Queue(maxsize=self._queue_size)
        subs = self._subscribers.setdefault(key, set())
        subs.add(q)

        task = self._tasks.get(key)
        if task is None or task.done():
            self._tasks[key] = asyncio.create_task(self._pump(key))

        try:
            while True:
                chunk = await q.get()
                if chunk is None:
                    break
                yield chunk
        finally:
            subs.discard(q)
            if not subs:
                self._subscribers.pop(key, None)
                t = self._tasks.pop(key, None)
                if t is not None and not t.done():
                    t.cancel()


_edge_stream_fanout = EdgeStreamFanout()


async def _proxy_edge_stream(gate_id: str, endpoint: str = "/stream"):
    """Proxy streaming MJPEG fan-out dari Edge Node (1 koneksi Pi untuk banyak viewer)."""
    async for chunk in _edge_stream_fanout.subscribe(gate_id, endpoint):
        yield chunk


@app.get("/api/stream/{gate_id}")
async def live_stream(gate_id: str):
    gate_id = gate_id.upper()
    _, env = get_settings()
    if _is_gate_edge(gate_id, env):
        return StreamingResponse(
            _proxy_edge_stream(gate_id, endpoint="/stream"),
            media_type="multipart/x-mixed-replace; boundary=frame",
            headers={
                "Cache-Control": "no-cache, no-store, must-revalidate",
                "Pragma": "no-cache",
                "X-Accel-Buffering": "no",
            },
        )

    stream = state.stream_registry.get(gate_id)
    if stream is None:
        raise HTTPException(
            status_code=404,
            detail=f"Gerbang {gate_id} tidak ditemukan atau belum dikonfigurasi",
        )

    return StreamingResponse(
        _mjpeg_generator(gate_id),
        media_type="multipart/x-mixed-replace; boundary=frame",
    )


@app.websocket("/ws/monitoring")
async def ws_monitoring(websocket: WebSocket):
    await websocket.accept()
    queue = await state.broadcaster.subscribe()
    try:
        while True:
            data = await queue.get()
            await websocket.send_json(data)
    except WebSocketDisconnect:
        state.broadcaster.unsubscribe(queue)
    except Exception:
        state.broadcaster.unsubscribe(queue)


class PayloadGerbang(BaseModel):
    gate_id: str
    arah: str
    timestamp: str
    motor: int = 0
    mobil: int = 0
    bus: int = 0
    truk: int = 0
    interval_menit: int = 5
    is_replay: bool | None = None
    batch_id: str | None = None
    counts_in: dict[str, int] | None = None
    counts_out: dict[str, int] | None = None


def _parse_event_timestamp(raw_ts: str | None) -> datetime:
    if raw_ts:
        try:
            dt = datetime.fromisoformat(raw_ts.replace("Z", "+00:00"))
            if dt.tzinfo is not None:
                dt = dt.astimezone().replace(tzinfo=None)
            return dt
        except ValueError:
            pass
    return datetime.now()


@app.post("/api/lapor-lalin")
async def terima_lapor_lalin(payload: PayloadGerbang, request: Request):
    """
    Endpoint Ingestion data lalu lintas dari Edge Node (Raspberry Pi 5 + Hailo-8L).
    Menerima agregasi interval (default 5 menit) dan memproses sesuai standar PKJI 2023.
    Mendukung deteksi replay offline idempoten & penyimpanan timestamp kejadian asli.
    """
    from src.config import get_pkji_config
    pkji = get_pkji_config()
    kapasitas_jalan = float(pkji.practical_capacity_c)

    now = time.time()
    gid = payload.gate_id.upper().replace("GERBANG_", "")
    client_ip = request.client.host if request.client else None

    # Simpan nilai last_seen SEBELUM diperbarui agar deteksi replay akurat
    prev_last_seen = state.edge_nodes.get(gid, {}).get("last_seen", 0.0) or 0.0
    if gid in state.edge_nodes:
        state.edge_nodes[gid]["last_seen"] = now
        state.edge_nodes[gid]["status"] = "online"
        if client_ip:
            state.edge_nodes[gid]["ip"] = client_ip

    # Konversi bobot EKR/EMP sesuai arah
    is_naik = payload.arah.lower() in ("menanjak", "in", "up", "padang_to_solok")
    if is_naik:
        emp_motor = float(pkji.ekr.motor)
        emp_mobil = float(pkji.ekr.mobil)
        emp_bus = float(pkji.ekr.bus)
        emp_truk = float(pkji.ekr.truck)
    else:
        emp_motor = float(pkji.ekr.motor)
        emp_mobil = float(pkji.ekr.mobil)
        emp_bus = float(pkji.subclasses.downhill.bb)
        emp_truk = float(pkji.subclasses.downhill.tb)

    interval = max(1, payload.interval_menit)
    pengali_jam = 60.0 / interval
    q_smp_interval = (
        (payload.motor * emp_motor)
        + (payload.mobil * emp_mobil)
        + (payload.bus * emp_bus)
        + (payload.truk * emp_truk)
    )
    volume_q_jam = round(q_smp_interval * pengali_jam, 2)
    ds = round(volume_q_jam / max(kapasitas_jalan, 1.0), 3)

    if ds < 0.60:
        status = "ARUS LANCAR"
    elif ds < 0.80:
        status = "ARUS STABIL / RAMAI"
    elif ds < 0.95:
        status = "ARUS TIDAK STABIL / RAWAN MACET"
    else:
        status = "MACET / ARUS JENUH"

    # Cek idempotency key agar retry tidak menyebabkan pencatatan ganda
    batch_id = payload.batch_id or f"{gid}:{payload.arah}:{payload.timestamp}"
    event_ts = _parse_event_timestamp(payload.timestamp)
    event_age_sec = max(0.0, (datetime.now() - event_ts).total_seconds())

    is_offline_replay = bool(
        payload.is_replay is True
        or (prev_last_seen <= 0.0)
        or ((now - prev_last_seen) > 30.0)
        or (event_age_sec > 90.0)
    )

    saved_count = 0
    is_duplicate = False
    if await asyncio.to_thread(has_edge_batch, batch_id):
        is_duplicate = True
        logger.info("[LAPOR-LALIN DUPLICATE SKIP] batch_id=%s sudah diproses sebelumnya.", batch_id)
    elif is_offline_replay:
        # Hanya daftarkan ke occupancy live jika kejadian masih dalam 2 jam terakhir
        update_live_occupancy = event_age_sec <= 7200.0
        bulk_items: list[dict] = []
        if payload.counts_in or payload.counts_out:
            for d_name, d_map in (("in", payload.counts_in or {}), ("out", payload.counts_out or {})):
                for c_name in ("motor", "mobil", "bus", "truck"):
                    count_val = int(d_map.get(c_name, 0) or 0)
                    for _ in range(max(0, count_val)):
                        bulk_items.append({
                            "gate_id": gid,
                            "direction": d_name,
                            "class_name": c_name,
                            "confidence": 0.90,
                            "timestamp": event_ts,
                        })
                        if update_live_occupancy:
                            if d_name == "in":
                                state.occupancy_manager.register_entry(c_name, gate=gid, direction="menanjak" if gid == "A" else "menurun")
                            else:
                                state.occupancy_manager.register_exit(c_name, gate=gid, direction="menurun" if gid == "A" else "menanjak")
        else:
            dir_str = "in" if is_naik else "out"
            classes_data = [("motor", payload.motor), ("mobil", payload.mobil), ("bus", payload.bus), ("truck", payload.truk)]
            for c_name, count_val in classes_data:
                if count_val > 0:
                    for _ in range(count_val):
                        bulk_items.append({
                            "gate_id": gid,
                            "direction": dir_str,
                            "class_name": c_name,
                            "confidence": 0.90,
                            "timestamp": event_ts,
                        })
                        if update_live_occupancy:
                            if dir_str == "in":
                                state.occupancy_manager.register_entry(c_name, gate=gid, direction="menanjak" if gid == "A" else "menurun")
                            else:
                                state.occupancy_manager.register_exit(c_name, gate=gid, direction="menurun" if gid == "A" else "menanjak")
        if bulk_items:
            saved_count = await asyncio.to_thread(save_crossings_bulk, bulk_items)
        await asyncio.to_thread(record_edge_batch, batch_id, gid, payload.timestamp)
    else:
        await asyncio.to_thread(record_edge_batch, batch_id, gid, payload.timestamp)

    logger.info(
        "[LAPOR-LALIN INGEST] %s (%s) -> Q=%.1f smp/jam, C=%.1f, DS=%.3f, Status=%s, replay=%s, saved=%d, dup=%s",
        payload.gate_id,
        payload.arah,
        volume_q_jam,
        kapasitas_jalan,
        ds,
        status,
        is_offline_replay,
        saved_count,
        is_duplicate,
    )

    return {
        "status": "sukses",
        "gate_id": payload.gate_id,
        "arah": payload.arah,
        "volume_smp_jam": volume_q_jam,
        "kapasitas_jalan": kapasitas_jalan,
        "derajat_kejenuhan_ds": ds,
        "keputusan_pakar": status,
        "is_replay": is_offline_replay,
        "saved_crossings": saved_count,
        "duplicate": is_duplicate,
    }


class EdgeHeartbeatPayload(BaseModel):
    gate_id: str
    backend: str = "hailo"
    fps: float = 0.0
    buffer_count: int = 0
    camera_connected: bool | None = None
    health: dict[str, Any] | None = None
    total_in: int | dict[str, Any] = 0
    total_out: int | dict[str, Any] = 0
    counts_in: dict[str, Any] = Field(default_factory=dict)
    counts_out: dict[str, Any] = Field(default_factory=dict)
    frame_width: int = 2560
    frame_height: int = 1440
    detection_count: int = 0
    track_count: int = 0
    timestamp: str | None = None


EdgeHeartbeatPayload.model_rebuild()


@app.post("/api/edge/heartbeat")
async def edge_heartbeat(payload: EdgeHeartbeatPayload, request: Request):
    """Menerima sinyal detak jantung (heartbeat) & status performa NPU dari Edge Node."""
    gid = payload.gate_id.upper().replace("GERBANG_", "")
    client_ip = request.client.host if request.client else None

    # Normalisasi hitungan dictionary per-kelas
    in_dict = dict(payload.counts_in) if isinstance(payload.counts_in, dict) and payload.counts_in else (
        payload.total_in if isinstance(payload.total_in, dict) else {}
    )
    out_dict = dict(payload.counts_out) if isinstance(payload.counts_out, dict) and payload.counts_out else (
        payload.total_out if isinstance(payload.total_out, dict) else {}
    )

    clean_in = {c: int(in_dict.get(c, 0)) for c in ("motor", "mobil", "bus", "truck")}
    clean_out = {c: int(out_dict.get(c, 0)) for c in ("motor", "mobil", "bus", "truck")}

    # Self-healing fallback: jika edge node belum mengirim counts_in di heartbeat, fetch langsung dari onsite HTTP /api/status secara non-blocking
    if not any(clean_in.values()) and client_ip:
        try:
            import httpx
            async with httpx.AsyncClient(timeout=1.5) as client:
                status_resp = await client.get(f"http://{client_ip}:8080/api/status")
                if status_resp.status_code == 200:
                    remote_data = status_resp.json()
                    if "counts_in" in remote_data and isinstance(remote_data["counts_in"], dict):
                        clean_in = {c: int(remote_data["counts_in"].get(c, 0)) for c in ("motor", "mobil", "bus", "truck")}
                    if "counts_out" in remote_data and isinstance(remote_data["counts_out"], dict):
                        clean_out = {c: int(remote_data["counts_out"].get(c, 0)) for c in ("motor", "mobil", "bus", "truck")}
        except Exception:
            pass

    total_in_val = sum(clean_in.values()) if any(clean_in.values()) else (
        int(payload.total_in) if not isinstance(payload.total_in, dict) else 0
    )
    total_out_val = sum(clean_out.values()) if any(clean_out.values()) else (
        int(payload.total_out) if not isinstance(payload.total_out, dict) else 0
    )

    # Jalankan delta processing di threadpool agar tidak memblokir event loop FastAPI
    await asyncio.to_thread(_process_edge_vehicle_deltas, gid, clean_in, clean_out)
    if gid == "B":
        state.occupancy_manager.set_dual_gate_mode(True)

    if gid in state.edge_nodes:
        now_ts = time.time()
        update_fields = {
            "status": "online",
            "last_seen": now_ts,
            "last_heartbeat": now_ts,
            "backend": payload.backend,
            "fps": round(payload.fps, 1),
            "buffer_count": payload.buffer_count,
            "counts": {"in": total_in_val, "out": total_out_val},
            "counts_in": clean_in,
            "counts_out": clean_out,
            "frame_width": payload.frame_width,
            "frame_height": payload.frame_height,
            "detection_count": payload.detection_count,
            "track_count": payload.track_count,
            "ip": client_ip,
        }
        if payload.camera_connected is not None:
            update_fields["camera_connected"] = payload.camera_connected
        if payload.health is not None:
            update_fields["health"] = payload.health
        state.edge_nodes[gid].update(update_fields)
    cal = state.edge_calibrations.get(gid)
    return {"status": "ok", "gate_id": gid, "calibration": cal}


@app.get("/api/edge/status")
async def edge_status():
    """Mengembalikan status konektivitas Edge Node Raspberry Pi 5 di lapangan."""
    return get_edge_nodes_status()


from __future__ import annotations

import threading
from datetime import datetime

from sqlalchemy import Column, DateTime, Float, Integer, String, create_engine, event, func
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker

from src.config import get_settings


class Base(DeclarativeBase):
    pass


class VehicleCrossing(Base):
    __tablename__ = "vehicle_crossings"

    id = Column(Integer, primary_key=True, autoincrement=True)
    timestamp = Column(DateTime, default=datetime.now, index=True)
    gate_id = Column(String(10), index=True)
    direction = Column(String(10))
    class_name = Column(String(20))
    confidence = Column(Float)
    track_id = Column(Integer, nullable=True)


class TrafficSnapshotRecord(Base):
    __tablename__ = "traffic_snapshots"

    id = Column(Integer, primary_key=True, autoincrement=True)
    timestamp = Column(DateTime, default=datetime.now, index=True)
    motor_on_road = Column(Integer, default=0)
    mobil_on_road = Column(Integer, default=0)
    bus_on_road = Column(Integer, default=0)
    truck_on_road = Column(Integer, default=0)
    volume_used = Column(Float, default=0.0)
    utilization_percent = Column(Float, default=0.0)
    status = Column(String(20))


class HourlyAggregate(Base):
    __tablename__ = "hourly_aggregates"

    id = Column(Integer, primary_key=True, autoincrement=True)
    hour_start = Column(DateTime, index=True)
    gate_id = Column(String(10))
    motor_count = Column(Integer, default=0)
    mobil_count = Column(Integer, default=0)
    bus_count = Column(Integer, default=0)
    truck_count = Column(Integer, default=0)
    total_count = Column(Integer, default=0)
    avg_utilization = Column(Float, default=0.0)
    dominant_status = Column(String(20))


class ProcessedEdgeBatch(Base):
    __tablename__ = "processed_edge_batches"

    batch_id = Column(String(128), primary_key=True)
    gate_id = Column(String(16), index=True)
    event_timestamp = Column(String(64), nullable=True)
    processed_at = Column(DateTime, default=datetime.now, index=True)


_engine = None
_SessionLocal = None


def init_db() -> sessionmaker[Session]:
    global _engine, _SessionLocal
    _, env = get_settings()
    db_url = env.database_url
    _engine = create_engine(db_url, connect_args={"check_same_thread": False})
    if db_url.startswith("sqlite"):
        @event.listens_for(_engine, "connect")
        def _set_sqlite_pragma(dbapi_connection, _connection_record):
            cur = dbapi_connection.cursor()
            try:
                cur.execute("PRAGMA journal_mode=WAL;")
                cur.execute("PRAGMA synchronous=NORMAL;")
            finally:
                cur.close()
    Base.metadata.create_all(_engine)
    _SessionLocal = sessionmaker(bind=_engine, autoflush=False, autocommit=False)
    return _SessionLocal


def get_session() -> Session:
    if _SessionLocal is None:
        init_db()
    return _SessionLocal()


_today_cache: dict | None = None
_today_cache_date: str | None = None
_cache_lock = threading.Lock()


def invalidate_today_cache() -> None:
    global _today_cache, _today_cache_date
    with _cache_lock:
        _today_cache = None
        _today_cache_date = None


def has_edge_batch(batch_id: str) -> bool:
    """Memeriksa apakah batch laporan edge dengan batch_id tertentu sudah pernah diproses."""
    if not batch_id:
        return False
    session = get_session()
    try:
        return session.query(ProcessedEdgeBatch.batch_id).filter_by(batch_id=batch_id).first() is not None
    finally:
        session.close()


def record_edge_batch(batch_id: str, gate_id: str, event_timestamp: str | None = None) -> None:
    """Mencatat batch_id laporan edge yang sudah berhasil diproses untuk mencegah duplikasi."""
    if not batch_id:
        return
    session = get_session()
    try:
        existing = session.query(ProcessedEdgeBatch.batch_id).filter_by(batch_id=batch_id).first()
        if existing is None:
            session.add(
                ProcessedEdgeBatch(
                    batch_id=batch_id,
                    gate_id=gate_id,
                    event_timestamp=event_timestamp,
                    processed_at=datetime.now(),
                )
            )
            session.commit()
    except Exception:
        session.rollback()
    finally:
        session.close()


def save_crossings_bulk(
    items: list[dict],
) -> int:
    """
    Menyimpan banyak event crossing dalam satu transaksi SQLite atomik (jauh lebih cepat
    dan tidak memblokir event loop saat replay offline buffer atau lonjakan batch).
    Setiap item: {gate_id, direction, class_name, confidence, track_id?, timestamp?}
    """
    if not items:
        return 0
    now_dt = datetime.now()
    today_str = now_dt.strftime("%Y-%m-%d")
    records: list[VehicleCrossing] = []
    today_updates: list[tuple[str, str]] = []

    for it in items:
        event_ts = it.get("timestamp") or now_dt
        records.append(
            VehicleCrossing(
                gate_id=it["gate_id"],
                direction=it["direction"],
                class_name=it["class_name"],
                confidence=float(it.get("confidence", 0.90)),
                track_id=it.get("track_id"),
                timestamp=event_ts,
            )
        )
        if event_ts.strftime("%Y-%m-%d") == today_str:
            today_updates.append((it["direction"], it["class_name"]))

    session = get_session()
    try:
        session.add_all(records)
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()

    if today_updates:
        global _today_cache, _today_cache_date
        with _cache_lock:
            if _today_cache is not None and _today_cache_date == today_str:
                for direction, class_name in today_updates:
                    target = _today_cache["in"] if direction == "in" else _today_cache["out"]
                    if class_name in target:
                        target[class_name] += 1
                        _today_cache["by_class"][class_name] = (
                            _today_cache["in"][class_name] + _today_cache["out"][class_name]
                        )
                        if direction == "in":
                            _today_cache["total_in"] += 1
                        else:
                            _today_cache["total_out"] += 1
            else:
                _today_cache = None
                _today_cache_date = None

    return len(records)


def save_crossing(
    gate_id: str,
    direction: str,
    class_name: str,
    confidence: float,
    track_id: int | None = None,
    timestamp: datetime | None = None,
) -> None:
    event_ts = timestamp if timestamp is not None else datetime.now()
    session = get_session()
    try:
        record = VehicleCrossing(
            gate_id=gate_id,
            direction=direction,
            class_name=class_name,
            confidence=confidence,
            track_id=track_id,
            timestamp=event_ts,
        )
        session.add(record)
        session.commit()
    finally:
        session.close()

    # Perbarui in-memory cache secara atomik hanya jika event bertanggal hari ini
    global _today_cache, _today_cache_date
    today_str = datetime.now().strftime("%Y-%m-%d")
    if event_ts.strftime("%Y-%m-%d") != today_str:
        return
    with _cache_lock:
        if _today_cache is not None and _today_cache_date == today_str:
            target = _today_cache["in"] if direction == "in" else _today_cache["out"]
            if class_name in target:
                target[class_name] += 1
                _today_cache["by_class"][class_name] = _today_cache["in"][class_name] + _today_cache["out"][class_name]
                if direction == "in":
                    _today_cache["total_in"] += 1
                else:
                    _today_cache["total_out"] += 1
        else:
            _today_cache = None
            _today_cache_date = None


def save_snapshot(snapshot_data: dict) -> None:
    session = get_session()
    try:
        on_road = snapshot_data.get("on_road", {})
        record = TrafficSnapshotRecord(
            motor_on_road=on_road.get("motor", 0),
            mobil_on_road=on_road.get("mobil", 0),
            bus_on_road=on_road.get("bus", 0),
            truck_on_road=on_road.get("truck", 0),
            volume_used=snapshot_data.get("volume_used_meter_lajur", 0),
            utilization_percent=snapshot_data.get("utilization_percent", 0),
            status=snapshot_data.get("status", "lancar"),
        )
        session.add(record)
        session.commit()
    finally:
        session.close()


def get_recent_snapshots(limit: int = 60) -> list[dict]:
    session = get_session()
    try:
        rows = (
            session.query(TrafficSnapshotRecord)
            .order_by(TrafficSnapshotRecord.timestamp.desc())
            .limit(limit)
            .all()
        )
        return [
            {
                "timestamp": r.timestamp.isoformat(),
                "on_road": {
                    "motor": r.motor_on_road,
                    "mobil": r.mobil_on_road,
                    "bus": r.bus_on_road,
                    "truck": r.truck_on_road,
                },
                "volume_used_meter_lajur": r.volume_used,
                "utilization_percent": r.utilization_percent,
                "status": r.status,
            }
            for r in reversed(rows)
        ]
    finally:
        session.close()


def clear_all_records() -> dict[str, int]:
    """Hapus semua event crossing, snapshot, dan agregat jam-an."""
    invalidate_today_cache()
    session = get_session()
    try:
        n_cross = session.query(VehicleCrossing).delete()
        n_snap = session.query(TrafficSnapshotRecord).delete()
        n_hour = session.query(HourlyAggregate).delete()
        session.commit()
        return {
            "vehicle_crossings": int(n_cross or 0),
            "traffic_snapshots": int(n_snap or 0),
            "hourly_aggregates": int(n_hour or 0),
        }
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


def _load_today_crossings_from_db() -> dict:
    empty = {"motor": 0, "mobil": 0, "bus": 0, "truck": 0}
    counts_in = dict(empty)
    counts_out = dict(empty)
    session = get_session()
    try:
        today = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0)
        rows = (
            session.query(
                VehicleCrossing.direction,
                VehicleCrossing.class_name,
                func.count(VehicleCrossing.id),
            )
            .filter(VehicleCrossing.timestamp >= today)
            .group_by(VehicleCrossing.direction, VehicleCrossing.class_name)
            .all()
        )
        for direction, class_name, n in rows:
            target = counts_in if direction == "in" else counts_out
            if class_name in target:
                target[class_name] = int(n)
        by_class = {k: counts_in[k] + counts_out[k] for k in empty}
        return {
            "in": counts_in,
            "out": counts_out,
            "by_class": by_class,
            "total_in": sum(counts_in.values()),
            "total_out": sum(counts_out.values()),
        }
    finally:
        session.close()


def get_today_crossings() -> dict:
    """
    Akumulasi event tersimpan hari ini (waktu lokal), per arah dan kelas.
    Menggunakan in-memory cache dengan pembaruan atomik O(1) agar tidak
    memblokir event loop async FastAPI (zero disk I/O di loop WebSocket 1Hz).
    """
    global _today_cache, _today_cache_date
    today_str = datetime.now().strftime("%Y-%m-%d")

    with _cache_lock:
        if _today_cache is None or _today_cache_date != today_str:
            _today_cache = _load_today_crossings_from_db()
            _today_cache_date = today_str
        # Kembalikan salinan snapshot agar aman dari mutasi eksternal
        c_in = dict(_today_cache["in"])
        c_out = dict(_today_cache["out"])
        by_cls = dict(_today_cache["by_class"])
        return {
            "in": c_in,
            "out": c_out,
            "by_class": by_cls,
            "total_in": _today_cache["total_in"],
            "total_out": _today_cache["total_out"],
        }

"""Abstract Base Detector and Common Geometric Helpers."""

from __future__ import annotations

from abc import ABC, abstractmethod
import logging
import numpy as np

logger = logging.getLogger(__name__)


def calculate_iou(a: list[int], b: list[int]) -> float:
    ax1, ay1, ax2, ay2 = a
    bx1, by1, bx2, by2 = b
    ix1, iy1 = max(ax1, bx1), max(ay1, by1)
    ix2, iy2 = min(ax2, bx2), min(ay2, by2)
    iw, ih = max(0, ix2 - ix1), max(0, iy2 - iy1)
    inter = iw * ih
    if inter <= 0:
        return 0.0
    area_a = max(0, ax2 - ax1) * max(0, ay2 - ay1)
    area_b = max(0, bx2 - bx1) * max(0, by2 - by1)
    union = area_a + area_b - inter
    return inter / union if union > 0 else 0.0


def deduplicate_boxes(vehicles: list[dict], iou_threshold: float = 0.55) -> list[dict]:
    """Menghilangkan duplikasi box jika tumpang tindih tinggi untuk objek fisik yang sama."""
    if len(vehicles) < 2:
        return vehicles
    keep = [True] * len(vehicles)
    for i in range(len(vehicles)):
        if not keep[i]:
            continue
        for j in range(i + 1, len(vehicles)):
            if not keep[j]:
                continue
            overlap = calculate_iou(vehicles[i]["bbox"], vehicles[j]["bbox"])
            if overlap < iou_threshold:
                continue
            if vehicles[i]["confidence"] >= vehicles[j]["confidence"]:
                keep[j] = False
            else:
                keep[i] = False
                break
    return [v for v, ok in zip(vehicles, keep) if ok]


def is_box_large_enough(bbox: list[int], frame_h: int, frame_w: int, kind: str = "vehicle") -> bool:
    """Filter partikel noise / artefak kecil agar tidak dihitung sebagai kendaraan."""
    x1, y1, x2, y2 = bbox
    w = max(0, x2 - x1)
    h = max(0, y2 - y1)
    area = w * h
    frame_area = max(1, frame_h * frame_w)
    if w < 22 or h < 28 or area < 700:
        return False
    if kind == "motor":
        return area >= 0.0012 * frame_area and h >= 0.045 * frame_h
    return area >= 0.0010 * frame_area and h >= 0.035 * frame_h


def refine_vehicle_class(local_name: str, bbox: list[int], frame_h: int, frame_w: int, conf: float) -> str:
    """Koreksi kasar bus/truck yang terlalu kecil (biasanya mobil jauh)."""
    if local_name not in ("bus", "truck"):
        return local_name
    x1, y1, x2, y2 = bbox
    area = max(1, (x2 - x1) * (y2 - y1))
    frac = area / max(1, frame_h * frame_w)
    height_frac = max(1, y2 - y1) / max(1, frame_h)
    if frac < 0.010 and height_frac < 0.14 and conf < 0.55:
        return "mobil"
    return local_name


def passes_confidence_gate(local_name: str, score: float, base_confidence: float) -> bool:
    """Terapkan gerbang confidence per kelas sesuai standar CONSTRAINTS.md."""
    if score < base_confidence:
        return False
    min_class_conf = 0.28 if local_name == "motor" else 0.18
    return score >= min_class_conf


class BaseDetector(ABC):
    """Antarmuka dasar untuk semua backend detektor kendaraan."""

    COCO_VEHICLE_IDS = {2: "car", 3: "motorcycle", 5: "bus", 7: "truck"}
    COCO_TWO_WHEEL_IDS = {1: "bicycle", 3: "motorcycle"}
    COCO_PERSON_ID = 0

    @abstractmethod
    def load(self) -> bool:
        """Memuat bobot model atau runtime NPU."""
        pass

    @property
    @abstractmethod
    def is_loaded(self) -> bool:
        """Status apakah model telah siap digunakan."""
        pass

    @abstractmethod
    def detect(self, frame: np.ndarray) -> list[dict]:
        """
        Melakukan inferensi deteksi kendaraan pada frame citra.

        Returns:
            List of dict: [{
                'bbox': [x1, y1, x2, y2],
                'confidence': float,
                'class_name': str,
                'class_coco': str
            }]
        """
        pass

"""Hailo-8L NPU vehicle detector implementation."""

from __future__ import annotations

import logging
import pathlib
from typing import Any
import cv2
import numpy as np

from src.config import ROOT_DIR, get_coco_to_local_map, get_detection_config, get_settings
from src.detection.base import (
    BaseDetector,
    deduplicate_boxes,
    is_box_large_enough,
    passes_confidence_gate,
    refine_vehicle_class,
)

logger = logging.getLogger(__name__)


class HailoDetector(BaseDetector):
    """
    Detektor kendaraan terakselerasi hardware NPU Hailo-8L (Raspberry Pi AI Kit).
    
    Mendukung runtime native via `pyhailort` pada Raspberry Pi OS,
    serta mode simulasi aman saat dijalankan di workstation laptop tanpa chip fisik.
    """

    def __init__(
        self,
        hef_path: str | pathlib.Path | None = None,
        mock_mode: bool = False,
        custom_classes: list[str] | None = None,
        color_format: str | None = None,
    ):
        self._cfg = get_detection_config()
        _, env = get_settings()
        self._coco_map = get_coco_to_local_map()
        self._mock_mode = mock_mode
        self._custom_classes = custom_classes if custom_classes is not None else self._cfg.hailo_classes
        self._color_format = (color_format or getattr(self._cfg, "hailo_color_format", "rgb")).lower()

        if hef_path is None:
            hef_rel = getattr(env, "hailo_hef_path", "") or getattr(self._cfg, "hef_path", "models/yolov8n.hef")
            resolved = pathlib.Path(hef_rel)
            self.hef_path = resolved if resolved.is_absolute() else (ROOT_DIR / resolved)
        else:
            self.hef_path = pathlib.Path(hef_path)

        self._loaded = False
        self._vdevice: Any = None
        self._target: Any = None
        self._infer_model: Any = None
        self._configured_infer_model: Any = None
        self._activation: Any = None
        self._infer_pipeline: Any = None
        self._input_vstream_name: str | None = None

    def load(self) -> bool:
        """Memuat runtime Hailo-8L dan file biner HEF."""
        if not self.hef_path.exists():
            logger.warning("File HEF Hailo tidak ditemukan di %s. Mencoba fallback ke download...", self.hef_path)
            try:
                from scripts.download_hailo_model import download_model
                download_model("yolov8n", output_dir=self.hef_path.parent)
            except Exception as e:
                logger.error("Gagal mendownload model Hailo otomatis: %s", e)

        try:
            # Mencoba import Hailo Runtime API (hanya ada jika hailo-all terpasang di Raspberry Pi)
            from hailo_platform import (  # type: ignore
                ConfigureParams,
                Device,
                FormatType,
                HailoSchedulingAlgorithm,
                HailoStreamInterface,
                HEF,
                InferVStreams,
                InputVStreamParams,
                OutputVStreamParams,
                VDevice,
            )

            logger.info("Menginisialisasi Hailo VDevice untuk arsitektur Hailo-8L...")
            
            vdevice = None
            init_errors = []
            last_err: Exception | None = None

            # Strategi 1: Direct Physical Allocation (Polos VDevice() standar Raspberry Pi AI Kit)
            try:
                vdevice = VDevice()
                logger.info("Hailo VDevice berhasil diinisialisasi via VDevice() polos.")
            except Exception as e_plain:
                init_errors.append(f"Plain VDevice: {e_plain}")
                last_err = e_plain

            # Strategi 1B: VDevice dengan parameter device_count=1
            if vdevice is None:
                try:
                    params = VDevice.create_params()
                    params.device_count = 1
                    vdevice = VDevice(params)
                    logger.info("Hailo VDevice berhasil diinisialisasi via VDevice(device_count=1).")
                except Exception as e_direct:
                    init_errors.append(f"Direct: {e_direct}")
                    last_err = e_direct

            # Strategi 2: Multi-Process Service (MPS) Mode (jika hailort.service aktif di Raspberry Pi OS)
            if vdevice is None:
                try:
                    params_mps = VDevice.create_params()
                    params_mps.scheduling_algorithm = HailoSchedulingAlgorithm.ROUND_ROBIN
                    params_mps.group_id = "SHARED"
                    params_mps.multi_process_service = True
                    vdevice = VDevice(params_mps)
                    logger.info("Hailo VDevice berhasil diinisialisasi via Multi-Process Service (MPS)!")
                except Exception as e_mps:
                    init_errors.append(f"MPS: {e_mps}")
                    last_err = e_mps

            # Strategi 3: Explicit Scan Device IDs
            if vdevice is None:
                try:
                    scan_devices = Device.scan()
                    if scan_devices:
                        params_scan = VDevice.create_params()
                        params_scan.device_ids = scan_devices
                        vdevice = VDevice(params_scan)
                        logger.info("Hailo VDevice berhasil diinisialisasi via explicit device ID: %s", scan_devices)
                    else:
                        raise RuntimeError("Device.scan() tidak menemukan device fisik aktif.")
                except Exception as e_scan:
                    init_errors.append(f"Device Scan: {e_scan}")
                    last_err = e_scan

            if vdevice is None:
                err_summary = " | ".join(init_errors)
                logger.error("Seluruh strategi alokasi Hailo VDevice gagal: %s", err_summary)
                if last_err is not None:
                    raise last_err
                raise RuntimeError(f"Gagal mengalokasikan Hailo VDevice: {err_summary}")

            self._vdevice = vdevice
            self._hef = HEF(str(self.hef_path))

            # Konfigurasi stream inferensi
            configure_params = ConfigureParams.create_from_hef(
                hef=self._hef, interface=HailoStreamInterface.PCIe
            )
            self._network_group = self._vdevice.configure(self._hef, configure_params)[0]
            self._network_group_params = self._network_group.create_params()

            self._input_vstream_params = InputVStreamParams.make(
                self._network_group, format_type=FormatType.UINT8
            )
            self._output_vstream_params = OutputVStreamParams.make(
                self._network_group, format_type=FormatType.FLOAT32
            )
            self._input_vstream_name = self._hef.get_input_vstream_infos()[0].name

            self._loaded = True
            self.init_error = None
            logger.info("Hailo-8L NPU berhasil dimuat dari %s!", self.hef_path)
            return True

        except ImportError:
            self.init_error = "Driver 'hailo_platform' (pyhailort) tidak terpasang"
            if self._mock_mode:
                logger.warning(
                    "Driver 'hailo_platform' tidak ditemukan. Menjalankan HailoDetector dalam mode mock simulasi."
                )
                self._loaded = True
                return True
            else:
                logger.info(
                    "Driver 'hailo_platform' (pyhailort) tidak ditemukan di environment ini."
                )
                self._loaded = False
                return False
        except Exception as e:
            err_msg = str(e)
            self.init_error = err_msg
            self._loaded = False
            self._mock_mode = False
            if "74" in err_msg or "HAILO_OUT_OF_PHYSICAL_DEVICES" in err_msg or "not enough free devices" in err_msg:
                logger.error(
                    "Gagal inisialisasi Hailo NPU: Chip Hailo-8L sedang sibuk atau terkunci oleh proses lain (status 74: HAILO_OUT_OF_PHYSICAL_DEVICES).\n"
                    "  [PANDUAN TROUBLESHOOTING RASPBERRY PI]:\n"
                    "  1. Cek layanan background Multi-Process Service (hailort.service):\n"
                    "       sudo systemctl stop hailort.service\n"
                    "     atau aktifkan ulang:\n"
                    "       sudo systemctl restart hailort.service\n"
                    "  2. Periksa dan bunuh proses python/zombie yang mengunci chip NPU:\n"
                    "       sudo fuser -v /dev/hailo0\n"
                    "       sudo fuser -k /dev/hailo0\n"
                    "  3. Pastikan izin akses file device (permissions):\n"
                    "       sudo chmod 666 /dev/hailo0\n"
                    "  4. Periksa status fisik via Hailo CLI:\n"
                    "       hailortcli scan"
                )
            else:
                logger.error("Gagal inisialisasi Hailo NPU: %s", e)
            return False

    @property
    def is_loaded(self) -> bool:
        return self._loaded

    @property
    def is_mock(self) -> bool:
        return self._mock_mode

    def _preprocess_frame(self, frame: np.ndarray) -> np.ndarray:
        """Resize frame ke 640x640 dan sesuaikan urutan channel warna (RGB/BGR) untuk Hailo NPU."""
        resized = cv2.resize(frame, (640, 640))
        if self._color_format == "rgb":
            resized = cv2.cvtColor(resized, cv2.COLOR_BGR2RGB)
        return np.expand_dims(resized, axis=0)

    def detect(self, frame: np.ndarray) -> list[dict]:
        """
        Menjalankan inferensi pada NPU Hailo-8L dan mengembalikan deteksi berstandar.
        """
        if not self._loaded:
            return []

        frame_h, frame_w = frame.shape[:2]

        if self._mock_mode:
            # Return safe empty or minimal structure in mock mode
            return []

        try:
            from hailo_platform import InferVStreams  # type: ignore

            # Preprocessing: resize ke 640x640 sesuai bentuk input model
            input_frame = self._preprocess_frame(frame)

            # Eksekusi inferensi via persistent PCIe NPU stream pipeline
            if self._infer_pipeline is None or self._activation is None:
                self._activation = self._network_group.activate(self._network_group_params)
                self._activation.__enter__()
                self._infer_pipeline = InferVStreams(
                    self._network_group,
                    self._input_vstream_params,
                    self._output_vstream_params,
                )
                self._infer_pipeline.__enter__()

            input_name = self._input_vstream_name or self._hef.get_input_vstream_infos()[0].name
            input_data = {input_name: input_frame}
            raw_outputs = self._infer_pipeline.infer(input_data)

            # Post-processing output Hailo YOLOv8
            return self._parse_hailo_output(raw_outputs, frame_w, frame_h)

        except Exception as e:
            logger.error("Error saat inferensi Hailo NPU: %s", e)
            if hasattr(self, "_infer_pipeline") and self._infer_pipeline is not None:
                try:
                    self._infer_pipeline.__exit__(None, None, None)
                except Exception:
                    pass
                self._infer_pipeline = None
            if hasattr(self, "_activation") and self._activation is not None:
                try:
                    self._activation.__exit__(None, None, None)
                except Exception:
                    pass
                self._activation = None
            return []

    def _resolve_class_names(self, cls_id: int) -> tuple[str, str] | None:
        """Petakan class ID Hailo (COCO 80 atau custom fine-tuned) ke (coco_name, local_name)."""
        if self._custom_classes:
            if 0 <= cls_id < len(self._custom_classes):
                local_name = self._custom_classes[cls_id].lower()
                return local_name, local_name
            return None
        if cls_id in self.COCO_TWO_WHEEL_IDS:
            coco_name = self.COCO_TWO_WHEEL_IDS[cls_id]
            return coco_name, self._coco_map.get("motorcycle", self._coco_map.get(coco_name, "motor"))
        if cls_id in self.COCO_VEHICLE_IDS:
            coco_name = self.COCO_VEHICLE_IDS[cls_id]
            return coco_name, self._coco_map.get(coco_name, coco_name)
        return None

    def _build_detection(
        self,
        ymin: float,
        xmin: float,
        ymax: float,
        xmax: float,
        score: float,
        cls_id: int,
        orig_w: int,
        orig_h: int,
    ) -> dict | None:
        names = self._resolve_class_names(cls_id)
        if names is None:
            return None
        coco_name, local_name = names
        if not passes_confidence_gate(local_name, score, self._cfg.confidence):
            return None

        x1 = max(0, int(round(xmin * orig_w)))
        y1 = max(0, int(round(ymin * orig_h)))
        x2 = min(orig_w, int(round(xmax * orig_w)))
        y2 = min(orig_h, int(round(ymax * orig_h)))
        bbox = [x1, y1, x2, y2]

        kind = "motor" if local_name == "motor" else "vehicle"
        if not is_box_large_enough(bbox, orig_h, orig_w, kind=kind):
            return None

        refined = refine_vehicle_class(local_name, bbox, orig_h, orig_w, score)
        return {
            "bbox": bbox,
            "confidence": score,
            "class_coco": coco_name,
            "class_name": refined,
        }

    def _parse_hailo_output(self, raw_outputs: Any, orig_w: int, orig_h: int) -> list[dict]:
        """Mengekstrak bounding box, skor, dan kelas dari output tensor Hailo (polimorfik)."""
        detections: list[dict] = []
        if not raw_outputs:
            return []

        tensors = list(raw_outputs.values()) if isinstance(raw_outputs, dict) else [raw_outputs]
        expected_class_lens = (len(self._custom_classes),) if self._custom_classes else (80, 85)

        for item in tensors:
            if item is None:
                continue

            unwrapped = item
            # Unwrap batch dimension jika bentuknya [1, ...]
            if isinstance(unwrapped, (list, tuple)) and len(unwrapped) == 1 and isinstance(unwrapped[0], (list, tuple, np.ndarray)):
                unwrapped = unwrapped[0]
            elif isinstance(unwrapped, np.ndarray) and unwrapped.ndim >= 3 and unwrapped.shape[0] == 1:
                unwrapped = unwrapped[0]

            # KASUS 1: Struktur per-kelas (80 kelas COCO atau custom classes)
            if (isinstance(unwrapped, (list, tuple)) or isinstance(unwrapped, np.ndarray)) and len(unwrapped) in expected_class_lens:
                for cls_id, class_dets in enumerate(unwrapped):
                    if class_dets is None or len(class_dets) == 0:
                        continue
                    dets_list = [class_dets] if (isinstance(class_dets, np.ndarray) and class_dets.ndim == 1) else class_dets
                    for det in dets_list:
                        if len(det) < 5:
                            continue
                        built = self._build_detection(
                            float(det[0]), float(det[1]), float(det[2]), float(det[3]), float(det[4]),
                            cls_id, orig_w, orig_h,
                        )
                        if built is not None:
                            detections.append(built)
                continue

            # KASUS 2: Matriks 2D [N, 6] dengan kolom [ymin, xmin, ymax, xmax, score, cls_id]
            if isinstance(unwrapped, np.ndarray):
                data = unwrapped if (unwrapped.ndim == 2 and unwrapped.shape[1] >= 6) else np.squeeze(unwrapped)
                if data.ndim == 1 and data.shape[0] >= 6:
                    data = data.reshape(1, -1)
                if data.ndim == 2 and data.shape[1] >= 6:
                    for row in data:
                        built = self._build_detection(
                            float(row[0]), float(row[1]), float(row[2]), float(row[3]),
                            float(row[4]), int(row[5]), orig_w, orig_h,
                        )
                        if built is not None:
                            detections.append(built)

        return deduplicate_boxes(detections)

    def close(self) -> None:
        """Melepaskan resource Hailo VDevice agar file descriptor fisik PCIe tidak terkunci."""
        try:
            if hasattr(self, "_infer_pipeline") and self._infer_pipeline is not None:
                self._infer_pipeline.__exit__(None, None, None)
                self._infer_pipeline = None
        except Exception:
            pass
        try:
            if hasattr(self, "_activation") and self._activation is not None:
                self._activation.__exit__(None, None, None)
                self._activation = None
        except Exception:
            pass
        try:
            if hasattr(self, "_vdevice") and self._vdevice is not None:
                if hasattr(self._vdevice, "release"):
                    self._vdevice.release()
                self._vdevice = None
        except Exception:
            pass
        self._loaded = False

    def __del__(self) -> None:
        self.close()

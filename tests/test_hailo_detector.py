"""Unit tests untuk pengujian parser polimorfik output Hailo-8L NPU."""

from __future__ import annotations

import numpy as np
import pytest

from src.detection.hailo_detector import HailoDetector


def test_hailo_parse_official_list_format():
    """Menguji parsing format resmi HailoRT NMS (list 80 array kelas)."""
    detector = HailoDetector(mock_mode=True)
    orig_w, orig_h = 1920, 1080

    # Buat list 80 kelas COCO kosong
    raw_outputs = [[] for _ in range(80)]

    # Kelas 2 (car) dengan 1 mobil: [ymin, xmin, ymax, xmax, score] (skala 0.0 - 1.0)
    raw_outputs[2] = np.array([
        [0.2, 0.3, 0.6, 0.7, 0.88]
    ], dtype=np.float32)

    # Kelas 3 (motorcycle) dengan 1 motor
    raw_outputs[3] = np.array([
        [0.4, 0.1, 0.8, 0.25, 0.75]
    ], dtype=np.float32)

    # Kelas 0 (person) - harus diabaikan jika bukan kendaraan
    raw_outputs[0] = np.array([
        [0.5, 0.5, 0.7, 0.6, 0.90]
    ], dtype=np.float32)

    dets = detector._parse_hailo_output({"yolov8_nms_postprocess": raw_outputs}, orig_w, orig_h)

    assert len(dets) == 2
    classes = {d["class_name"] for d in dets}
    assert "mobil" in classes
    assert "motor" in classes

    car = next(d for d in dets if d["class_name"] == "mobil")
    assert car["confidence"] == pytest.approx(0.88, abs=1e-3)
    # Bounding box harus diskalakan ke dimensi citra
    assert car["bbox"] == [int(0.3 * 1920), int(0.2 * 1080), int(0.7 * 1920), int(0.6 * 1080)]


def test_hailo_parse_matrix_2d_format():
    """Menguji format alternatif matriks 2D (N, 6) [ymin, xmin, ymax, xmax, score, cls_id]."""
    detector = HailoDetector(mock_mode=True)
    orig_w, orig_h = 1280, 720

    tensor = np.array([
        [0.1, 0.2, 0.4, 0.5, 0.92, 2.0],  # Car (cls 2)
        [0.3, 0.4, 0.7, 0.8, 0.85, 7.0],  # Truck (cls 7)
        [0.5, 0.5, 0.6, 0.6, 0.10, 2.0],  # Low confidence car (< 0.25) -> filtered
    ], dtype=np.float32)

    dets = detector._parse_hailo_output({"output": tensor}, orig_w, orig_h)
    assert len(dets) == 2
    classes = {d["class_name"] for d in dets}
    assert "mobil" in classes
    assert "truck" in classes


def test_hailo_parse_3d_array_format():
    """Menguji format array 3D (80, N, 5)."""
    detector = HailoDetector(mock_mode=True)
    orig_w, orig_h = 1000, 1000

    arr = np.zeros((80, 1, 5), dtype=np.float32)
    # Bus (cls 5)
    arr[5, 0] = [0.1, 0.1, 0.5, 0.5, 0.80]

    dets = detector._parse_hailo_output({"stream": arr}, orig_w, orig_h)
    assert len(dets) == 1
    assert dets[0]["class_name"] == "bus"
    assert dets[0]["bbox"] == [100, 100, 500, 500]


def test_hailo_parse_empty_or_malformed():
    """Menguji ketahanan parser saat menerima output kosong atau invalid."""
    detector = HailoDetector(mock_mode=True)
    assert detector._parse_hailo_output({}, 1920, 1080) == []
    assert detector._parse_hailo_output(None, 1920, 1080) == []
    assert detector._parse_hailo_output({"out": []}, 1920, 1080) == []


def test_hailo_parse_custom_classes_list_and_matrix():
    """Menguji parsing model custom 4 kelas hasil fine-tuning (motor, mobil, bus, truck)."""
    detector = HailoDetector(mock_mode=True, custom_classes=["motor", "mobil", "bus", "truck"])
    orig_w, orig_h = 1920, 1080

    # Format list 4 kelas
    raw_list = [
        np.array([[0.4, 0.1, 0.65, 0.2, 0.65]], dtype=np.float32),   # 0: motor
        np.array([[0.2, 0.3, 0.5, 0.6, 0.90]], dtype=np.float32),    # 1: mobil
        np.empty((0, 5), dtype=np.float32),                          # 2: bus
        np.array([[0.15, 0.55, 0.65, 0.9, 0.85]], dtype=np.float32), # 3: truck
    ]
    dets = detector._parse_hailo_output({"custom_nms": raw_list}, orig_w, orig_h)
    assert len(dets) == 3
    assert {d["class_name"] for d in dets} == {"motor", "mobil", "truck"}

    # Format matriks 2D [N, 6]
    mat = np.array([
        [0.2, 0.2, 0.6, 0.5, 0.88, 2.0],  # 2: bus
    ], dtype=np.float32)
    dets_mat = detector._parse_hailo_output({"out": mat}, orig_w, orig_h)
    assert len(dets_mat) == 1
    assert dets_mat[0]["class_name"] == "bus"


def test_hailo_filters_tiny_noise_and_low_conf_motor():
    """Menguji filter partikel noise dan ambang confidence motor (0.28) pada HailoDetector."""
    detector = HailoDetector(mock_mode=True)
    orig_w, orig_h = 1920, 1080

    raw_outputs = [[] for _ in range(80)]
    # Motor dengan confidence 0.20 (< 0.28) harus ditolak
    raw_outputs[3] = np.array([
        [0.4, 0.1, 0.6, 0.2, 0.20],
        # Noise partikel sangat kecil (10x10 px) meski conf tinggi harus ditolak
        [0.5, 0.5, 0.505, 0.505, 0.95],
    ], dtype=np.float32)
    # Mobil valid
    raw_outputs[2] = np.array([
        [0.3, 0.3, 0.55, 0.55, 0.72],
    ], dtype=np.float32)

    dets = detector._parse_hailo_output({"out": raw_outputs}, orig_w, orig_h)
    assert len(dets) == 1
    assert dets[0]["class_name"] == "mobil"


def test_hailo_preprocess_converts_bgr_to_rgb():
    """Memastikan frame OpenCV BGR dikonversi ke RGB saat color_format='rgb'."""
    detector = HailoDetector(mock_mode=True, color_format="rgb")
    bgr_frame = np.zeros((10, 10, 3), dtype=np.uint8)
    bgr_frame[:, :] = [10, 20, 200]  # B=10, G=20, R=200

    rgb_in = detector._preprocess_frame(bgr_frame)
    assert rgb_in.shape == (1, 640, 640, 3)
    assert rgb_in.dtype == np.uint8
    assert tuple(rgb_in[0, 0, 0]) == (200, 20, 10)

    detector_bgr = HailoDetector(mock_mode=True, color_format="bgr")
    bgr_in = detector_bgr._preprocess_frame(bgr_frame)
    assert tuple(bgr_in[0, 0, 0]) == (10, 20, 200)


def test_hailo_detect_end_to_end_with_mocked_hailo_platform():
    """Memastikan detect() mengimpor InferVStreams dan mengeksekusi pipeline tanpa NameError."""
    from unittest.mock import MagicMock, patch
    from src.config import ROOT_DIR

    detector = HailoDetector(hef_path=ROOT_DIR / "models" / "yolov8n.hef", mock_mode=False)

    mock_hp = MagicMock()
    mock_vdevice = MagicMock()
    mock_network_group = MagicMock()
    mock_vdevice.configure.return_value = [mock_network_group]
    mock_hp.VDevice.return_value = mock_vdevice

    raw_outputs = [[] for _ in range(80)]
    raw_outputs[2] = np.array([[0.3, 0.3, 0.6, 0.6, 0.85]], dtype=np.float32)

    mock_pipeline = MagicMock()
    mock_pipeline.__enter__.return_value = mock_pipeline
    mock_pipeline.infer.return_value = {"out": raw_outputs}
    mock_hp.InferVStreams.return_value = mock_pipeline

    with patch.dict("sys.modules", {"hailo_platform": mock_hp}):
        assert detector.load() is True
        frame = np.zeros((1440, 2560, 3), dtype=np.uint8)
        dets = detector.detect(frame)

    assert len(dets) == 1
    assert dets[0]["class_name"] == "mobil"

#!/usr/bin/env bash
# ==============================================================================
# Script Kompilasi Model YOLOv8 ke Hailo-8L (.hef) Menggunakan Docker
# Referensi: Hailo AI Software Suite & Dataflow Compiler (DFC)
# ==============================================================================
set -e

MODEL_NAME=${1:-"yolov8n"}
ONNX_PATH=${2:-"models/${MODEL_NAME}.onnx"}
OUTPUT_DIR=${3:-"models"}
NUM_CLASSES=${4:-"80"}
CALIB_DIR=${5:-"data/calibration"}

echo "=== Memulai Kompilasi Hailo DFC untuk ${MODEL_NAME} ==="
echo "Input ONNX : ${ONNX_PATH}"
echo "Output Dir : ${OUTPUT_DIR}"
echo "Classes    : ${NUM_CLASSES}"

if [ ! -f "${ONNX_PATH}" ]; then
    echo "ERROR: File ${ONNX_PATH} tidak ditemukan!"
    exit 1
fi

# Pastikan folder output ada
mkdir -p "${OUTPUT_DIR}"

CALIB_ARGS=()
if [ -d "${CALIB_DIR}" ] && [ "$(ls -A "${CALIB_DIR}" 2>/dev/null)" ]; then
    echo "Calib Dir  : ${CALIB_DIR}"
    CALIB_ARGS=(--calib-path "${CALIB_DIR}")
else
    echo "PERINGATAN: Folder kalibrasi ${CALIB_DIR} kosong/tidak ada; menggunakan kalibrasi default DFC."
fi

# Menjalankan Hailo Model Zoo Compiler di dalam container Docker
# Catatan: Memerlukan Docker Desktop terpasang dengan WSL2 engine
docker run --rm \
    -v "$(pwd)":/workspace \
    -w /workspace \
    hailo_ai_software_suite:latest \
    hailomz compile "${MODEL_NAME}" \
        --ckpt "${ONNX_PATH}" \
        --hw-arch hailo8l \
        --classes "${NUM_CLASSES}" \
        "${CALIB_ARGS[@]}" \
        --output-dir "${OUTPUT_DIR}"

echo "=== Kompilasi Selesai! File HEF tersimpan di ${OUTPUT_DIR} ==="

#!/usr/bin/env bash
# ==============================================================================
# Script Setup SSH & Tailscale Mesh VPN untuk Node Edge Headless (Raspberry Pi 5)
# Penggunaan:
#   ./scripts/setup_tailscale_edge.sh A                 # Gerbang A (tanpa subnet router)
#   ./scripts/setup_tailscale_edge.sh B 192.168.20.0/24 # Gerbang B + akses LAN kamera PoE
# ==============================================================================

set -e

GATE="${1:-A}"
SUBNET_ROUTE="${2:-}"
TARGET_HOSTNAME="sitinjau-gate-$(echo "$GATE" | tr '[:upper:]' '[:lower:]')"

echo "=============================================================="
echo "  SETUP REMOTE SSH + TAILSCALE — GERBANG ${GATE}"
echo "=============================================================="

# 1. Set Hostname agar mudah dikenali di MagicDNS Tailscale
echo "[1/4] Mengatur hostname ke '${TARGET_HOSTNAME}'..."
sudo hostnamectl set-hostname "$TARGET_HOSTNAME"

# 2. Pastikan layanan OpenSSH aktif
echo "[2/4] Memastikan layanan SSH aktif saat boot..."
sudo systemctl enable --now ssh

# 3. Instal Tailscale jika belum terpasang
if ! command -v tailscale &> /dev/null; then
    echo "[3/4] Menginstal Tailscale..."
    curl -fsSL https://tailscale.com/install.sh | sh
else
    echo "[3/4] Tailscale sudah terpasang ($(tailscale version | head -n 1))."
fi

sudo systemctl enable --now tailscaled

# 4. Aktifkan IP forwarding jika menggunakan subnet router kamera PoE
TS_ARGS=(--ssh "--hostname=${TARGET_HOSTNAME}")
if [ -n "$SUBNET_ROUTE" ]; then
    echo "[4/4] Mengaktifkan IP forwarding & mengiklankan subnet kamera (${SUBNET_ROUTE})..."
    printf "net.ipv4.ip_forward = 1\nnet.ipv6.conf.all.forwarding = 1\n" | sudo tee /etc/sysctl.d/99-tailscale.conf > /dev/null
    sudo sysctl -p /etc/sysctl.d/99-tailscale.conf
    TS_ARGS+=("--advertise-routes=${SUBNET_ROUTE}")
else
    echo "[4/4] Menghubungkan ke jaringan Tailscale (--ssh)..."
fi

sudo tailscale up "${TS_ARGS[@]}"

TS_IP=$(tailscale ip -4 2>/dev/null || echo "<belum tersedia>")
echo ""
echo "=============================================================="
echo "  TAILSCALE SIAP!"
echo "  Hostname MagicDNS : ${TARGET_HOSTNAME}"
echo "  IP Tailscale IPv4 : ${TS_IP}"
echo ""
echo "  LANGKAH WAJIB DI DASHBOARD TAILSCALE (login.tailscale.com):"
echo "  1. Klik node '${TARGET_HOSTNAME}' -> pilih 'Disable key expiry'"
if [ -n "$SUBNET_ROUTE" ]; then
echo "  2. Edit route settings -> centang subnet '${SUBNET_ROUTE}'"
fi
echo "  3. Di .env Server Pusat (laptop/VPS), isi:"
echo "     GATE_${GATE}_MODE=edge"
echo "     GATE_${GATE}_EDGE_URL=http://${TS_IP}:8080"
echo "=============================================================="

#!/usr/bin/env bash
# ==============================================================================
# Sitinjau Laut — Edge Network, Tailscale & Service Watchdog
# Menjaga Raspberry Pi 5 tetap otomatis pulih setelah mati listrik / putus internet
#
# Instalasi (jalankan sekali sebagai root / sudo di Raspberry Pi):
#   sudo cp scripts/edge_watchdog.sh /usr/local/bin/sitinjau-watchdog.sh
#   sudo chmod +x /usr/local/bin/sitinjau-watchdog.sh
#   echo "*/2 * * * * root /usr/local/bin/sitinjau-watchdog.sh" | sudo tee /etc/cron.d/sitinjau-watchdog
#
# Rekomendasi tambahan (matikan Wi-Fi Power Save agar koneksi tidak tidur):
#   sudo nmcli con modify "UPPKB LUBUK SELASIH" 802-11-wireless.powersave 2
# ==============================================================================

set -u

LOG_FILE="/var/log/sitinjau-watchdog.log"
MAX_LOG_BYTES=2097152         # 2 MB maksimum agar disk tidak penuh
FAIL_COUNT_FILE="/run/sitinjau_net_fail_count"
REBOOT_STATE_FILE="/var/lib/sitinjau_watchdog_last_reboot"
MAX_NET_FAILS=12              # 12 x 2 menit = ~24 menit tanpa internet sebelum pertimbangkan reboot
MIN_UPTIME_BEFORE_REBOOT=900  # 15 menit (cegah boot-loop saat router masih mati)
REBOOT_COOLDOWN_SEC=7200      # Maksimal 1 reboot per 2 jam saat ISP mati lama
WIFI_FALLBACK_NAME="${WIFI_FALLBACK_NAME:-UPPKB LUBUK SELASIH}"

# Rotasi log sederhana jika melebihi batas ukuran
if [ -f "$LOG_FILE" ]; then
    log_size=$(stat -c%s "$LOG_FILE" 2>/dev/null || echo 0)
    if [ "$log_size" -gt "$MAX_LOG_BYTES" ]; then
        tail -n 1000 "$LOG_FILE" > "${LOG_FILE}.tmp" && mv "${LOG_FILE}.tmp" "$LOG_FILE"
    fi
fi

log() {
    echo "$(date '+%Y-%m-%d %H:%M:%S') [WATCHDOG] $*" >> "$LOG_FILE"
}

check_internet() {
    ping -c 1 -W 3 1.1.1.1 >/dev/null 2>&1 || ping -c 1 -W 3 8.8.8.8 >/dev/null 2>&1
}

get_uptime_sec() {
    awk '{print int($1)}' /proc/uptime 2>/dev/null || echo 0
}

# 1. Pastikan layanan inti Edge AI tetap berjalan & merespons (beri jeda startup >30 detik)
if ! systemctl is-active --quiet sitinjau-edge.service; then
    log "sitinjau-edge.service tidak aktif -> restart..."
    systemctl restart sitinjau-edge.service
else
    active_ts=$(systemctl show sitinjau-edge.service -p ActiveEnterTimestampMonotonic --value 2>/dev/null || echo 0)
    now_mono=$(awk '{print int($1 * 1000000)}' /proc/uptime 2>/dev/null || echo 0)
    if [ "$active_ts" -gt 0 ] && [ $((now_mono - active_ts)) -gt 30000000 ]; then
        if ! curl -fsS --max-time 4 http://127.0.0.1:8080/api/status >/dev/null 2>&1; then
            log "sitinjau-edge.service tidak merespons di :8080 -> restart..."
            systemctl restart sitinjau-edge.service
        fi
    fi
fi

# 2. Cek konektivitas internet & pulihkan otomatis
if check_internet; then
    if [ -f "$FAIL_COUNT_FILE" ]; then
        rm -f "$FAIL_COUNT_FILE"
        log "Koneksi internet kembali normal."
    fi
else
    fails=0
    [ -f "$FAIL_COUNT_FILE" ] && fails=$(cat "$FAIL_COUNT_FILE" 2>/dev/null || echo 0)
    fails=$((fails + 1))
    echo "$fails" > "$FAIL_COUNT_FILE"
    log "Internet terputus (kegagalan ke-${fails}/${MAX_NET_FAILS}). Mencoba reconnect..."

    # Coba hidupkan ulang interface kabel (eth0) atau fallback Wi-Fi prioritas
    if command -v nmcli >/dev/null 2>&1; then
        nmcli networking on >/dev/null 2>&1 || true
        nmcli device connect eth0 >/dev/null 2>&1 || true
        sleep 3
        if ! check_internet; then
            nmcli connection up "$WIFI_FALLBACK_NAME" >/dev/null 2>&1 || true
        fi
    fi

    # Reboot sebagai jalan terakhir jika gagal terlalu lama, uptime cukup aman, DAN sudah lewat cooldown 2 jam
    uptime_sec=$(get_uptime_sec)
    now_epoch=$(date +%s)
    last_reboot_epoch=0
    [ -f "$REBOOT_STATE_FILE" ] && last_reboot_epoch=$(cat "$REBOOT_STATE_FILE" 2>/dev/null || echo 0)
    since_last_reboot=$((now_epoch - last_reboot_epoch))
    if [ "$fails" -ge "$MAX_NET_FAILS" ] && [ "$uptime_sec" -ge "$MIN_UPTIME_BEFORE_REBOOT" ] && [ "$since_last_reboot" -ge "$REBOOT_COOLDOWN_SEC" ]; then
        log "Internet mati >= ${MAX_NET_FAILS} siklus, uptime ${uptime_sec}s, cooldown ${since_last_reboot}s -> reboot sistem!"
        echo "$now_epoch" > "$REBOOT_STATE_FILE"
        rm -f "$FAIL_COUNT_FILE"
        systemctl reboot
    elif [ "$fails" -ge "$MAX_NET_FAILS" ]; then
        log "Internet masih mati (${fails} siklus), namun reboot ditunda (cooldown ${since_last_reboot}s/${REBOOT_COOLDOWN_SEC}s)."
    fi
    exit 0
fi

# 3. Pastikan Tailscale aktif & punya IP tailnet 100.x
if ! systemctl is-active --quiet tailscaled; then
    log "tailscaled tidak aktif -> restart..."
    systemctl restart tailscaled
    sleep 3
fi

if ! tailscale ip -4 >/dev/null 2>&1; then
    log "Tailscale tidak memiliki IPv4 tailnet -> restart tailscaled..."
    systemctl restart tailscaled
    sleep 3
    tailscale up --timeout=15s >/dev/null 2>&1 || true
fi

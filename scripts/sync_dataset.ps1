<#
.SYNOPSIS
    Sinkronisasi otomatis (inkremental) foto dataset dari Raspberry Pi A & B ke folder luar proyek (default: E:\LPPM).
.DESCRIPTION
    Hanya mengunduh foto baru yang belum ada di folder lokal agar hemat kuota 4G.
    Memanfaatkan Tailscale SSH (`sitinjau-gate-a`, `sitinjau-gate-b`).
#>
param(
    [string]$DestRoot = "E:\LPPM",
    [string]$SshUser = "lppmupi",
    [string]$RemoteRepo = "~/Intelligent-Transportation-System-Sitinjau-Lawuik"
)

$ErrorActionPreference = "Stop"

if (-not (Test-Path $DestRoot)) {
    New-Item -ItemType Directory -Path $DestRoot -Force | Out-Null
}

function Get-OnlineTailscaleHosts {
    try {
        $raw = & tailscale status --json 2>$null
        if (-not $raw) { return @() }
        $data = $raw | ConvertFrom-Json
        $online = @()
        if ($data.Peer) {
            foreach ($prop in $data.Peer.PSObject.Properties) {
                $peer = $prop.Value
                if ($peer.Online -eq $true -and $peer.HostName) {
                    $online += $peer.HostName.ToLower()
                }
            }
        }
        return $online
    } catch {
        return @()
    }
}

function Sync-GateDataset {
    param(
        [string]$GateId,
        [string]$HostName,
        [string[]]$OnlineHosts
    )

    $gateFolder = "gate_$GateId"
    if ($OnlineHosts.Count -gt 0 -and ($OnlineHosts -notcontains $HostName.ToLower())) {
        Write-Host "[$gateFolder] Node '$HostName' sedang offline di Tailscale, dilewati." -ForegroundColor Yellow
        return
    }

    $remoteBase = "$RemoteRepo/data/frames"
    $target = "$SshUser@$HostName"
    $findCmd = "if [ -d $remoteBase/$gateFolder ]; then cd $remoteBase && find $gateFolder -type f -name '*.jpg' | sort; fi"

    $remoteFiles = & ssh -o ConnectTimeout=8 -o BatchMode=yes $target $findCmd 2>&1
    if ($LASTEXITCODE -ne 0) {
        Write-Warning "[$gateFolder] Gagal SSH ke $target : $remoteFiles"
        return
    }

    $remoteList = @($remoteFiles | ForEach-Object { $_.ToString().Trim() } | Where-Object { $_ -like "$gateFolder/*.jpg" })
    if ($remoteList.Count -eq 0) {
        Write-Host "[$gateFolder] Belum ada foto dataset di Pi ($HostName)." -ForegroundColor Gray
        return
    }

    $missingFiles = New-Object System.Collections.Generic.List[string]
    foreach ($relPath in $remoteList) {
        $localPath = Join-Path $DestRoot ($relPath -replace "/", "\")
        if (-not (Test-Path $localPath)) {
            $missingFiles.Add($relPath)
        }
    }

    if ($missingFiles.Count -eq 0) {
        Write-Host "[$gateFolder] Sudah sinkron ($($remoteList.Count) foto sudah ada di $DestRoot\$gateFolder)." -ForegroundColor Green
        return
    }

    Write-Host "[$gateFolder] Menarik $($missingFiles.Count) foto baru dari $HostName ke $DestRoot\$gateFolder..." -ForegroundColor Cyan
    $tmpList = [System.IO.Path]::GetTempFileName()
    try {
        # Gunakan LF agar terbaca bersih oleh tar -T di Linux
        $lfContent = ($missingFiles -join "`n") + "`n"
        [System.IO.File]::WriteAllText($tmpList, $lfContent, (New-Object System.Text.UTF8Encoding($false)))

        $cmdLine = "type `"$tmpList`" | ssh -o ConnectTimeout=10 -o BatchMode=yes $target `"cd $remoteBase && tar -cf - -T -`" | C:\Windows\System32\tar.exe -xf - -C `"$DestRoot`""
        cmd /c $cmdLine
        if ($LASTEXITCODE -ne 0) {
            Write-Warning "[$gateFolder] Terjadi error saat menyalin arsip tar (exit=$LASTEXITCODE)."
        } else {
            Write-Host "[$gateFolder] Selesai! $($missingFiles.Count) foto baru tersimpan di $DestRoot\$gateFolder." -ForegroundColor Green
        }
    } finally {
        Remove-Item $tmpList -Force -ErrorAction SilentlyContinue
    }
}

$onlineHosts = Get-OnlineTailscaleHosts
$gates = @(
    @{ Id = "A"; Host = "sitinjau-gate-a" },
    @{ Id = "B"; Host = "sitinjau-gate-b" }
)

foreach ($g in $gates) {
    Sync-GateDataset -GateId $g.Id -HostName $g.Host -OnlineHosts $onlineHosts
}

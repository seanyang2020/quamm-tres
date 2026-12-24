# Windows PowerShell 5.1. Read local state only. No COM access or uploads.
param([ValidateRange(1,65535)][int]$Port = 8780)
$ErrorActionPreference = 'Stop'
function Read-DeskSnapshot([string]$Route) {
    $req = [System.Net.HttpWebRequest]::Create("http://127.0.0.1:$Port/api/$Route")
    $req.Proxy = $null
    $req.AllowAutoRedirect = $false
    $req.Timeout = 5000
    $req.ReadWriteTimeout = 5000
    $res = $req.GetResponse()
    try {
        $reader = New-Object System.IO.StreamReader($res.GetResponseStream())
        try { ConvertFrom-Json -InputObject $reader.ReadToEnd() }
        finally { $reader.Dispose() }
    } finally { $res.Dispose() }
}
function Get-DeskCode($Value) {
    if ($Value -is [string] -and $Value -match '^[a-zA-Z0-9_.-]{1,40}$') { return $Value }
    return $null
}
function Get-DeskPortSummary($Item) {
    $reason = 'check_center_receipt'
    if ($Item.hidden) { $reason = 'hidden' }
    elseif ($Item.reg_enabled -eq $false) { $reason = 'not_selected' }
    elseif ($Item.allocated) { $reason = 'allocated' }
    elseif (!$Item.online) { $reason = 'offline' }
    elseif ($Item.serial_busy -or $Item.health -eq 'blocked') { $reason = 'serial_busy' }
    elseif (!$Item.tcp_port -or !$Item.tcp_endpoint) { $reason = 'missing_tcp' }
    elseif (!$Item.fingerprint.identity.sn -and !$Item.fingerprint.identity.mac) { $reason = 'weak_identity' }
    [ordered]@{
        com = $Item.com
        state = $reason
        online = [bool]$Item.online
        selected = [bool]$Item.reg_enabled
        hidden = [bool]$Item.hidden
        allocated = [bool]$Item.allocated
        tcp_port = [int]$Item.tcp_port
        share = Get-DeskCode $Item.share_state
        session_open = [bool]$Item.session.open
        serial_busy = [bool]$Item.serial_busy
        probe = Get-DeskCode $Item.probe.status
        error_code = Get-DeskCode $Item.probe.error_code
        has_board_sn = [bool]$Item.fingerprint.identity.sn
        has_mac = [bool]$Item.fingerprint.identity.mac
        has_kernel = [bool]$Item.fingerprint.system.kernel
        has_usb_id = [bool]$Item.sn
    }
}
$report = [ordered]@{
    timestamp = [DateTimeOffset]::Now.ToString('o')
    machine = $env:COMPUTERNAME
    http_port = $Port
    ports = @()
    recent_events = @()
}
try {
    $health = Read-DeskSnapshot 'health'
    if ($health.app -ne 'deskserialhub') { throw 'Wrong local service' }
    $report.version = Get-DeskCode $health.elsb_version
    $data = Read-DeskSnapshot 'ports?online=0&include_hidden=1&selected_only=0'
    $report.tcp_enabled = [bool]$data.tcp_enabled
    $report.remapping = [bool]$data.tcp_remap_inflight
    $report.auth = Get-DeskCode $data.auth_state
    $report.registration = Get-DeskCode $data.registrar.state
    $report.degraded = [bool]($data.busy -or $data.degraded)
    foreach ($item in $data.ports) {
        if ($item.com -in @('COM4','COM5')) { $report.ports += Get-DeskPortSummary $item }
    }
} catch {
    $report.snapshot_error = $_.Exception.GetType().Name
    if ($_.Exception.Response) { $report.http_status = [int]$_.Exception.Response.StatusCode }
}
# Log evidence is restricted to event codes. Do not export arbitrary log lines.
try {
    $folder = Join-Path $env:LOCALAPPDATA 'deskserialhub\logs'
    $log = Get-ChildItem -LiteralPath $folder -File -Filter 'elsb-????????.log' |
        Sort-Object LastWriteTime -Descending | Select-Object -First 1
    if ($log) {
        $events = foreach ($line in (Get-Content -LiteralPath $log.FullName -Tail 2000 -Encoding UTF8)) {
            if ($line -notmatch '^([0-9-]{10} [0-9:]{8}).*?\b(COM[45])\b') { continue }
            $at = $Matches[1]
            $com = $Matches[2]
            $code = switch -Regex ($line) {
                '等待注册|接线未确认' { 'registration_required'; break }
                '已收回' { 'detached'; break }
                '设备在租|串口使用中' { 'protected'; break }
                'TRES_DENIED' { 'denied'; break }
                '已恢复参与共享' { 'eligible_again'; break }
                '端口分配失败|未分配 TCP' { 'missing_tcp'; break }
                '占用重探成功' { 'reopened'; break }
                '串口已有会话|open_failed|串口被占用' { 'open_failed_or_busy'; break }
                '自动注销|离线端口' { 'absent'; break }
                'attach COM' { 'attached'; break }
            }
            if ($code) { [ordered]@{at=$at; com=$com; code=$code} }
        }
        $report.recent_events = @($events | Select-Object -Last 50)
    }
} catch { $report.log_error = $_.Exception.GetType().Name }
$file = 'DSH-{0}-{1}.json' -f $env:COMPUTERNAME, (Get-Date -Format 'yyyyMMdd-HHmmss-fff')
$path = Join-Path ([Environment]::GetFolderPath('DesktopDirectory')) $file
$json = ConvertTo-Json -InputObject $report -Depth 6
[IO.File]::WriteAllText($path, $json, (New-Object System.Text.UTF8Encoding($false)))
Write-Output "Saved: $path"
if ($report.snapshot_error) { Write-Warning 'Local API unavailable. Report is partial.' }

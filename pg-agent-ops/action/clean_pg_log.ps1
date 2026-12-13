# clean_pg_log.ps1 - delete PG log files older than retention_days (min 7 enforced here too)
# Output: single-line JSON on last line. ASCII only (PS 5.1 safe).
param(
    [int]$retention_days = 14,
    [string]$log_dir = 'E:\PostgreSQL\18\Data\log'
)
$ErrorActionPreference = 'Stop'
$actionKey = 'clean_pg_log'
function Emit-Result([bool]$ok, [string]$msg, [bool]$rolledBack) {
    [PSCustomObject]@{
        success = $ok; message = $msg; rollback_triggered = $rolledBack
        action_key = $actionKey; timestamp = (Get-Date).ToUniversalTime().ToString('o')
    } | ConvertTo-Json -Compress
}
try {
    if ($retention_days -lt 7) { throw 'retention_days must be >= 7' }
    if (-not (Test-Path $log_dir)) { throw "log_dir not found: $log_dir" }
    $cutoff = (Get-Date).AddDays(-$retention_days)
    $files = Get-ChildItem -Path $log_dir -File -Include '*.log','*.csv' -Recurse |
        Where-Object { $_.LastWriteTime -lt $cutoff }
    $n = 0; $bytes = 0
    foreach ($f in $files) { $bytes += $f.Length; Remove-Item $f.FullName -Force; $n++ }
    Emit-Result $true "deleted $n files, $([math]::Round($bytes/1MB,1)) MB freed (retention=$retention_days d)" $false
} catch {
    Emit-Result $false $_.Exception.Message $false
    exit 1
}
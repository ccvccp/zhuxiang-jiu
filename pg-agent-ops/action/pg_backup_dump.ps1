# pg_backup_dump.ps1 - pg_dump custom-format backup to E:\pg_backup; verify size > 0.
param(
    [Parameter(Mandatory=$true)][string]$db_name,
    [string]$backup_dir = 'E:\pg_backup'
)
$ErrorActionPreference = 'Stop'
$actionKey = 'pg_backup_dump'
$pgdump = 'D:\PostgreSQL\18\bin\pg_dump.exe'
$outFile = ''
function Emit-Result([bool]$ok, [string]$msg, [bool]$rb) {
    [PSCustomObject]@{ success=$ok; message=$msg; rollback_triggered=$rb
        action_key=$actionKey; timestamp=(Get-Date).ToUniversalTime().ToString('o')
    } | ConvertTo-Json -Compress
}
try {
    $allow = @('zhuxiang_db','postgres','hive','ubts','pg_agent_ops')
    if ($allow -notcontains $db_name) { throw "db_name not in whitelist: $db_name" }
    New-Item -ItemType Directory -Path $backup_dir -Force | Out-Null
    $stamp = Get-Date -Format 'yyyyMMdd_HHmmss'
    $outFile = Join-Path $backup_dir ("{0}_{1}.dump" -f $db_name, $stamp)
    & $pgdump -U postgres -h localhost -Fc -f $outFile $db_name 2>&1 | Out-Null
    if ($LASTEXITCODE -ne 0) { throw "pg_dump rc=$LASTEXITCODE" }
    if (-not (Test-Path $outFile)) { throw 'dump file missing' }
    $size = (Get-Item $outFile).Length
    if ($size -le 0) { throw 'dump file empty' }
    Emit-Result $true "backup ok: $outFile ($([math]::Round($size/1MB,2)) MB)" $false
} catch {
    $rb = $false
    if ($outFile -and (Test-Path $outFile)) { Remove-Item $outFile -Force; $rb = $true }
    Emit-Result $false ($_.Exception.Message + $(if ($rb) { ' [partial dump removed]' } else { '' })) $rb
    exit 1
}
# pg_backup_rollback.ps1 - remove a specific failed/partial dump file (never touches good backups).
param([string]$dump_file = '')
$ErrorActionPreference = 'Stop'
function Emit-Result([bool]$ok, [string]$msg, [bool]$rb) {
    [PSCustomObject]@{ success=$ok; message=$msg; rollback_triggered=$rb
        action_key='pg_backup_dump'; timestamp=(Get-Date).ToUniversalTime().ToString('o')
    } | ConvertTo-Json -Compress
}
try {
    if (-not $dump_file) { Emit-Result $true 'nothing to roll back (no dump file specified)' $false; exit 0 }
    $root = 'E:\pg_backup'
    $full = [IO.Path]::GetFullPath($dump_file)
    if (-not $full.StartsWith($root, [StringComparison]::OrdinalIgnoreCase)) { throw 'path outside backup dir' }
    if (Test-Path $full) { Remove-Item $full -Force; Emit-Result $true "removed partial dump: $full" $true }
    else { Emit-Result $true 'dump already absent, idempotent' $false }
} catch {
    Emit-Result $false $_.Exception.Message $false
    exit 1
}
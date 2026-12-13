# vacuum_analyze_rollback.ps1 - VACUUM is non-transactional and safe; record honest marker.
param([string]$state_dir = '')
$ErrorActionPreference = 'Stop'
function Emit-Result([bool]$ok, [string]$msg, [bool]$rb) {
    [PSCustomObject]@{ success=$ok; message=$msg; rollback_triggered=$rb
        action_key='vacuum_analyze'; timestamp=(Get-Date).ToUniversalTime().ToString('o')
    } | ConvertTo-Json -Compress
}
try {
    if (-not $state_dir) { $state_dir = Join-Path (Split-Path $PSScriptRoot -Parent) 'logs\action_state' }
    New-Item -ItemType Directory -Path $state_dir -Force | Out-Null
    $marker = Join-Path $state_dir ("vacuum_rollback_{0}.json" -f (Get-Date -Format 'yyyyMMddHHmmss'))
    '{"note":"VACUUM ANALYZE cannot be undone and does not need undo; stats refresh is benign"}' |
        Set-Content -Path $marker -Encoding ASCII
    Emit-Result $true "non-transactional benign action; marker recorded: $marker" $true
} catch {
    Emit-Result $false $_.Exception.Message $false
    exit 1
}
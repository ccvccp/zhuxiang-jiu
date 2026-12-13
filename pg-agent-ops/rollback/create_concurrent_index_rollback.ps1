# create_concurrent_index_rollback.ps1 - drop the index created by this action (explicit name only).
param(
    [Parameter(Mandatory=$true)][string]$db_name,
    [Parameter(Mandatory=$true)][string]$index_name
)
$ErrorActionPreference = 'Stop'
$psql = 'D:\PostgreSQL\18\bin\psql.exe'
function Emit-Result([bool]$ok, [string]$msg, [bool]$rb) {
    [PSCustomObject]@{ success=$ok; message=$msg; rollback_triggered=$rb
        action_key='create_concurrent_index'; timestamp=(Get-Date).ToUniversalTime().ToString('o')
    } | ConvertTo-Json -Compress
}
try {
    $allow = @('zhuxiang_db','postgres','hive','ubts')
    if ($allow -notcontains $db_name) { throw 'db_name not in whitelist' }
    if ($index_name -notmatch '^idx_[a-zA-Z0-9_]{1,60}$') { throw 'bad index_name' }
    & $psql -U postgres -h localhost -d $db_name -v ON_ERROR_STOP=1 `
        -c "DROP INDEX CONCURRENTLY IF EXISTS $index_name;" 2>&1 | Out-Null
    if ($LASTEXITCODE -ne 0) { throw "psql rc=$LASTEXITCODE" }
    Emit-Result $true "index $index_name dropped (rollback)" $true
} catch {
    Emit-Result $false $_.Exception.Message $false
    exit 1
}
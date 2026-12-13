# vacuum_analyze.ps1 - VACUUM ANALYZE one db (optionally one table). pgpass auth, no password here.
param(
    [Parameter(Mandatory=$true)][string]$db_name,
    [string]$table_name = ''
)
$ErrorActionPreference = 'Stop'
$actionKey = 'vacuum_analyze'
$psql = 'D:\PostgreSQL\18\bin\psql.exe'
function Emit-Result([bool]$ok, [string]$msg, [bool]$rb) {
    [PSCustomObject]@{ success=$ok; message=$msg; rollback_triggered=$rb
        action_key=$actionKey; timestamp=(Get-Date).ToUniversalTime().ToString('o')
    } | ConvertTo-Json -Compress
}
try {
    $allow = @('zhuxiang_db','postgres','hive','ubts')
    if ($allow -notcontains $db_name) { throw "db_name not in whitelist: $db_name" }
    if ($table_name -and $table_name -notmatch '^[a-zA-Z_][a-zA-Z0-9_.]{0,120}$') { throw 'bad table_name' }
    $sql = 'VACUUM ANALYZE;'
    if ($table_name) { $sql = "VACUUM ANALYZE $table_name;" }
    & $psql -U postgres -h localhost -d $db_name -v ON_ERROR_STOP=1 -c $sql 2>&1 | Out-Null
    if ($LASTEXITCODE -ne 0) { throw "psql rc=$LASTEXITCODE" }
    Emit-Result $true "VACUUM ANALYZE done on $db_name $table_name" $false
} catch {
    Emit-Result $false $_.Exception.Message $false
    exit 1
}
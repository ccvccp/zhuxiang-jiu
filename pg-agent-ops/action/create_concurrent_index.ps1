# create_concurrent_index.ps1 - CREATE INDEX CONCURRENTLY with pre-check (no duplicate).
# On failure drops INVALID index (rollback built in).
param(
    [Parameter(Mandatory=$true)][string]$db_name,
    [Parameter(Mandatory=$true)][string]$table_name,
    [Parameter(Mandatory=$true)][string]$column_name,
    [Parameter(Mandatory=$true)][string]$index_name
)
$ErrorActionPreference = 'Stop'
$actionKey = 'create_concurrent_index'
$psql = 'D:\PostgreSQL\18\bin\psql.exe'
function Emit-Result([bool]$ok, [string]$msg, [bool]$rb) {
    [PSCustomObject]@{ success=$ok; message=$msg; rollback_triggered=$rb
        action_key=$actionKey; timestamp=(Get-Date).ToUniversalTime().ToString('o')
    } | ConvertTo-Json -Compress
}
function Invoke-Psql([string]$db, [string]$sql) {
    $out = & $psql -U postgres -h localhost -d $db -v ON_ERROR_STOP=1 -t -A -c $sql 2>&1
    if ($LASTEXITCODE -ne 0) { throw ("psql rc=$LASTEXITCODE : " + ($out -join ' ')) }
    return ($out -join "`n").Trim()
}
try {
    $allow = @('zhuxiang_db','postgres','hive','ubts')
    if ($allow -notcontains $db_name) { throw "db_name not in whitelist" }
    if ($table_name  -notmatch '^[a-zA-Z_][a-zA-Z0-9_.]{0,120}$') { throw 'bad table_name' }
    if ($column_name -notmatch '^[a-zA-Z_][a-zA-Z0-9_]{0,60}$')   { throw 'bad column_name' }
    if ($index_name  -notmatch '^idx_[a-zA-Z0-9_]{1,60}$')        { throw 'bad index_name' }
    $exists = Invoke-Psql $db_name "SELECT 1 FROM pg_indexes WHERE indexname = '$index_name';"
    if ($exists) { Emit-Result $true "index $index_name already exists, idempotent skip" $false; exit 0 }
    $null = Invoke-Psql $db_name "CREATE INDEX CONCURRENTLY $index_name ON $table_name ($column_name);"
    Emit-Result $true "index $index_name created on $table_name($column_name)" $false
} catch {
    $rb = $false
    try {
        $invalid = & $psql -U postgres -h localhost -d $db_name -t -A -c `
            "SELECT 1 FROM pg_index i JOIN pg_class c ON c.oid=i.indexrelid WHERE c.relname='$index_name' AND NOT i.indisvalid;" 2>$null
        if ($invalid) {
            & $psql -U postgres -h localhost -d $db_name -c "DROP INDEX CONCURRENTLY IF EXISTS $index_name;" 2>&1 | Out-Null
            $rb = $true
        }
    } catch { }
    Emit-Result $false ($_.Exception.Message + $(if ($rb) { ' [INVALID index dropped]' } else { '' })) $rb
    exit 1
}
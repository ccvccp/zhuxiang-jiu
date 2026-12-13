# essd_modify_iops_rollback.ps1 - restore previous provisioned IOPS from state file.
param([Parameter(Mandatory=$true)][string]$disk_id)
$ErrorActionPreference = 'Stop'
$stateDir = Join-Path (Split-Path $PSScriptRoot -Parent) 'logs\action_state'
function Emit-Result([bool]$ok, [string]$msg, [bool]$rb) {
    [PSCustomObject]@{ success=$ok; message=$msg; rollback_triggered=$rb
        action_key='essd_modify_iops'; timestamp=(Get-Date).ToUniversalTime().ToString('o')
    } | ConvertTo-Json -Compress
}
try {
    if ($disk_id -notmatch '^d-[a-z0-9]{8,32}$') { throw 'bad disk_id' }
    $stateFile = Join-Path $stateDir ("essd_prev_{0}.json" -f $disk_id)
    if (-not (Test-Path $stateFile)) { throw "no prev state for $disk_id; manual review required" }
    $state = Get-Content $stateFile -Raw | ConvertFrom-Json
    & aliyun ecs ModifyDiskSpec --DiskId $disk_id --ProvisionedIops ([int]$state.prev_iops) | Out-Null
    if ($LASTEXITCODE -ne 0) { throw "rollback ModifyDiskSpec rc=$LASTEXITCODE" }
    Remove-Item $stateFile -Force
    Emit-Result $true "restored iops=$($state.prev_iops) on $disk_id" $true
} catch {
    Emit-Result $false $_.Exception.Message $false
    exit 1
}
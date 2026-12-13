# essd_modify_iops.ps1 - adjust ESSD AutoPL provisioned IOPS via aliyun CLI.
# Captures previous value to state file BEFORE change; rollback restores it.
# Requires aliyun CLI configured on host; missing CLI => honest failure (fail-closed).
param(
    [Parameter(Mandatory=$true)][string]$disk_id,
    [Parameter(Mandatory=$true)][int]$target_iops
)
$ErrorActionPreference = 'Stop'
$actionKey = 'essd_modify_iops'
$stateDir = Join-Path (Split-Path $PSScriptRoot -Parent) 'logs\action_state'
function Emit-Result([bool]$ok, [string]$msg, [bool]$rb) {
    [PSCustomObject]@{ success=$ok; message=$msg; rollback_triggered=$rb
        action_key=$actionKey; timestamp=(Get-Date).ToUniversalTime().ToString('o')
    } | ConvertTo-Json -Compress
}
try {
    if ($disk_id -notmatch '^d-[a-z0-9]{8,32}$') { throw 'bad disk_id' }
    if ($target_iops -lt 1000 -or $target_iops -gt 50000) { throw 'target_iops out of range' }
    $cli = Get-Command aliyun -ErrorAction SilentlyContinue
    if (-not $cli) { throw 'aliyun CLI not installed/configured on host; refuse to guess' }
    $desc = & aliyun ecs DescribeDisks --DiskIds "[`"$disk_id`"]" | ConvertFrom-Json
    $disk = $desc.Disks.Disk | Select-Object -First 1
    if (-not $disk) { throw "disk not found: $disk_id" }
    $prev = [int]$disk.ProvisionedIops
    New-Item -ItemType Directory -Path $stateDir -Force | Out-Null
    $stateFile = Join-Path $stateDir ("essd_prev_{0}.json" -f $disk_id)
    @{ disk_id = $disk_id; prev_iops = $prev; target_iops = $target_iops
       ts = (Get-Date).ToUniversalTime().ToString('o') } |
        ConvertTo-Json -Compress | Set-Content -Path $stateFile -Encoding ASCII
    & aliyun ecs ModifyDiskSpec --DiskId $disk_id --ProvisionedIops $target_iops | Out-Null
    if ($LASTEXITCODE -ne 0) { throw "ModifyDiskSpec rc=$LASTEXITCODE" }
    Emit-Result $true "iops $prev -> $target_iops on $disk_id (prev saved: $stateFile)" $false
} catch {
    Emit-Result $false $_.Exception.Message $false
    exit 1
}
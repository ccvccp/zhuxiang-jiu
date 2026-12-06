# Host metrics via CIM (locale-independent class names; works on zh-CN Windows).
# Output: single-line JSON. Read-only, no side effects.
$ErrorActionPreference = 'Stop'
$cpu = (Get-CimInstance Win32_Processor | Measure-Object -Property LoadPercentage -Average).Average
$os = Get-CimInstance Win32_OperatingSystem
$memPct = [math]::Round(100.0 * (1.0 - ($os.FreePhysicalMemory / $os.TotalVisibleMemorySize)), 1)
$disks = Get-CimInstance Win32_LogicalDisk -Filter "DriveType=3"
$diskPct = 0.0
$diskDetail = @()
foreach ($d in $disks) {
    if ($d.Size -gt 0) {
        $used = [math]::Round(100.0 * (1.0 - ($d.FreeSpace / $d.Size)), 1)
        if ($used -gt $diskPct) { $diskPct = $used }
        $diskDetail += @{ drive = $d.DeviceID; used_pct = $used; free_gb = [math]::Round($d.FreeSpace / 1GB, 1) }
    }
}
[PSCustomObject]@{
    cpu_pct     = [math]::Round([double]$cpu, 1)
    mem_pct     = $memPct
    disk_pct    = $diskPct
    disks       = $diskDetail
    free_mem_mb = [math]::Round($os.FreePhysicalMemory / 1KB, 0)
} | ConvertTo-Json -Compress -Depth 4
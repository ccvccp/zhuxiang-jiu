<#
  01-disks.ps1 —— 目标机 i-2zebz5dnx9903xdsbi7m 数据盘初始化
  依据: 方案 V9.0 第五十九 / 六十八章；本机两块 ESSD AutoPL 数据盘：
        d-2ze4q9pyo91zy3qv279t   80 GiB   5800 IOPS  → D:   应用 / 缓存 / 日志 / 证书
        d-2ze07r378z8p9mw3j5fb 2000 GiB  50010 IOPS  → E:   数据库 / 证据 / 语料 / 备份
  纪律:
    · 默认只做盘点，不改任何磁盘；必须显式 -Apply 才初始化 / 分区 / 格式化。
    · 已有分区的盘一律不格式化，只校正盘符（防止误毁既有数据）。
    · 只用 GPT + NTFS + 64KB 簇（PostgreSQL 在 NTFS 上的推荐簇大小）。
  用法:
        powershell -ExecutionPolicy Bypass -File 01-disks.ps1
        powershell -ExecutionPolicy Bypass -File 01-disks.ps1 -Apply
#>
[CmdletBinding()]
param(
    [int]$SmallGB = 80,
    [int]$BigGB = 2000,
    [string]$SmallLetter = 'D',
    [string]$BigLetter = 'E',
    [switch]$Apply
)

$ErrorActionPreference = 'Stop'

function Assert-Admin {
    $id = [Security.Principal.WindowsIdentity]::GetCurrent()
    $p = New-Object Security.Principal.WindowsPrincipal($id)
    if (-not $p.IsInRole([Security.Principal.WindowsBuiltinRole]::Administrator)) {
        throw '需要以管理员身份运行（右键 PowerShell → 以管理员身份运行）'
    }
}

function Format-GB([double]$bytes) { return [math]::Round($bytes / 1GB, 1) }

$mode = if ($Apply) { 'APPLY（会写入磁盘）' } else { 'DRY-RUN（只盘点）' }
Write-Host "== 01-disks.ps1  模式: $mode =="
Assert-Admin

# ---------------------------------------------------------------- 盘点
$disks = Get-Disk | Sort-Object Number
$disks | Select-Object Number, FriendlyName,
    @{n = 'SizeGB'; e = { Format-GB $_.Size } },
PartitionStyle, IsBoot, IsSystem, IsOffline, OperationalStatus |
    Format-Table -AutoSize | Out-String | Write-Host

function Find-DataDisk([int]$gb) {
    $lo = $gb * 0.92
    $hi = $gb * 1.08
    $hit = @($disks | Where-Object {
            -not $_.IsBoot -and -not $_.IsSystem -and
            (Format-GB $_.Size) -ge $lo -and (Format-GB $_.Size) -le $hi
        })
    if ($hit.Count -eq 0) {
        throw "未找到约 $gb GiB 的数据盘；请先在控制台确认该盘已挂载到本实例"
    }
    if ($hit.Count -gt 1) {
        throw "有 $($hit.Count) 块盘都约 $gb GiB（盘号 $($hit.Number -join ',')），请人工指定后再执行"
    }
    return $hit[0]
}

function Assert-LetterFree([string]$letter) {
    $used = @((Get-PSDrive -PSProvider FileSystem).Name)
    if ($used -contains $letter) {
        $vol = Get-Volume -DriveLetter $letter -ErrorAction SilentlyContinue
        Write-Host "  ! 盘符 $letter 已被占用（卷标签 $($vol.FileSystemLabel) / 剩余 $(Format-GB $vol.SizeRemaining) GiB），跳过自动分配"
        return $false
    }
    return $true
}

function Initialize-DataDisk([object]$disk, [string]$letter, [string]$label) {
    Write-Host "-- 盘 $($disk.Number) [$label] → $letter`:"

    if ($disk.IsOffline) {
        if (-not $Apply) { Write-Host '   [dry] 处于离线状态，将置为在线'; return }
        Set-Disk -Number $disk.Number -IsOffline $false
        $disk = Get-Disk -Number $disk.Number
        Write-Host '   已置为在线'
    }

    if ($disk.PartitionStyle -eq 'RAW') {
        if (-not $Apply) { Write-Host "   [dry] 未初始化，将建 GPT + 单分区 + NTFS 64K → $letter"; return }
        if (-not (Assert-LetterFree $letter)) { return }
        Initialize-Disk -Number $disk.Number -PartitionStyle GPT | Out-Null
        $part = New-Partition -DiskNumber $disk.Number -UseMaximumSize -DriveLetter $letter
        Format-Volume -Partition $part -FileSystem NTFS -AllocationUnitSize 65536 `
            -NewFileSystemLabel $label -Confirm:$false -Force | Out-Null
        Write-Host "   已初始化并格式化：$letter (NTFS 64K, 标签 $label)"
        return
    }

    # 已有分区：绝不格式化，只保证盘符与文件系统符合预期
    $part = Get-Partition -DiskNumber $disk.Number |
        Sort-Object Size -Descending | Select-Object -First 1
    $vol = Get-Volume -Partition $part -ErrorAction SilentlyContinue
    if (-not $vol -or $vol.FileSystem -notin @('NTFS', 'ReFS')) {
        throw "盘 $($disk.Number) 已有分区但文件系统为 '$($vol.FileSystem)'，需人工确认，脚本不处理"
    }
    if ($vol.DriveLetter -ne $letter) {
        if (-not $Apply) {
            Write-Host "   [dry] 卷标签 $($vol.FileSystemLabel) 盘符 $($vol.DriveLetter) → 将改为 $letter"; return
        }
        Set-Partition -DriveLetter $vol.DriveLetter -NewDriveLetter $letter
        Write-Host "   盘符已改为 $letter"
    }
    else {
        Write-Host "   $letter 已就绪（$($vol.FileSystem) / 剩余 $(Format-GB $vol.SizeRemaining) GiB）"
    }
}

$smallDisk = Find-DataDisk $SmallGB
$bigDisk = Find-DataDisk $BigGB
if ($smallDisk.Number -eq $bigDisk.Number) {
    throw '两处匹配命中同一块盘，请用 -SmallGB / -BigGB 明确区分'
}

Initialize-DataDisk $smallDisk $SmallLetter 'hive-app'
Initialize-DataDisk $bigDisk $BigLetter 'hive-data'

# ---------------------------------------------------------------- 目录
# D: 应用盘（80 GiB）：代码、虚拟环境、Redis、日志、nginx、证书、ACME 挑战
# E: 数据盘（2000 GiB）：PGDATA、证据产物、方案语料、备份
$dirs = @(
    "${SmallLetter}:\hive"
    "${SmallLetter}:\hive\venv"
    "${SmallLetter}:\deploy"
    "${SmallLetter}:\nginx"
    "${SmallLetter}:\nginx\conf\conf.d"
    "${SmallLetter}:\nginx\temp"
    "${SmallLetter}:\acme"
    "${SmallLetter}:\certs"
    "${SmallLetter}:\win-acme"
    "${SmallLetter}:\nssm"
    "${SmallLetter}:\redis"
    "${SmallLetter}:\logs"
    "${SmallLetter}:\logs\nginx"
    "${SmallLetter}:\logs\health"
    "${BigLetter}:\pgsql"
    "${BigLetter}:\pgsql\data"
    "${BigLetter}:\artifacts"
    "${BigLetter}:\docs"
    "${BigLetter}:\backups"
    "${BigLetter}:\backups\pg"
    "${BigLetter}:\backups\artifacts"
)

Write-Host '-- 目录'
if (-not $Apply) {
    Write-Host "   [dry] 将创建 $($dirs.Count) 个目录"
    $dirs | ForEach-Object { Write-Host "         $_" }
}
else {
    foreach ($d in $dirs) {
        if (-not (Test-Path -LiteralPath $d)) {
            New-Item -ItemType Directory -Path $d -Force | Out-Null
            Write-Host "   + $d"
        }
    }
    # 关闭"最后访问时间"更新，减少 PostgreSQL 数据目录的元数据写放大
    & fsutil behavior set disablelastaccess 1 | Out-Null
    Write-Host '   已关闭 NTFS 最后访问时间更新（disablelastaccess=1）'
}

# ---------------------------------------------------------------- 复核
Write-Host '== 结果 =='
foreach ($l in @($SmallLetter, $BigLetter)) {
    $v = Get-Volume -DriveLetter $l -ErrorAction SilentlyContinue
    if ($v) {
        Write-Host ("   {0}: {1}  总 {2} GiB  剩余 {3} GiB  标签 {4}" -f `
                $l, $v.FileSystem, (Format-GB $v.Size), (Format-GB $v.SizeRemaining), $v.FileSystemLabel)
    }
    else {
        Write-Host "   $l ：未就绪（DRY-RUN 属正常）"
    }
}
if (-not $Apply) { Write-Host '本次为 DRY-RUN，确认无误后加 -Apply 再执行一次。' }

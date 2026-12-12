# ============================================================
# 竹香酒系统 一键体检脚本（中文输出）
# 用途: 不打开任何网页, 直接在窗口里打印一份中文健康报告
# 用法:
#   .\scripts\health-check.ps1
# 说明: 主机资源数据取自 Windows 本机真实值(非 Docker 虚拟机视图)
# ============================================================

$ErrorActionPreference = 'SilentlyContinue'

function Line { Write-Host ('─' * 52) -ForegroundColor DarkGray }
function Title($t) { Write-Host ''; Write-Host "  $t" -ForegroundColor Cyan }

Write-Host ''
Write-Host '════════════════════════════════════════════════════' -ForegroundColor Cyan
Write-Host '            竹香酒系统  体检报告' -ForegroundColor White
Write-Host ("            " + (Get-Date -Format 'yyyy-MM-dd HH:mm:ss')) -ForegroundColor DarkGray
Write-Host '════════════════════════════════════════════════════' -ForegroundColor Cyan

# ---------- 1. 业务服务 ----------
Title '【一】业务服务'
$issues = @()

# 后端（注意：/api/health 需要鉴权会返回 401，探活必须用 /api/decision/health）
try {
    $sw = [Diagnostics.Stopwatch]::StartNew()
    $r = Invoke-WebRequest -Uri 'http://127.0.0.1:8000/api/decision/health' -UseBasicParsing -TimeoutSec 5
    $sw.Stop()
    if ($r.StatusCode -eq 200) {
        $j = $r.Content | ConvertFrom-Json
        $up = $j.details.uptime
        Write-Host ("  ✓ 后端接口        正常 (耗时 {0} 毫秒, 已运行 {1})" -f $sw.ElapsedMilliseconds, $up) -ForegroundColor Green
    } else {
        Write-Host ("  ✗ 后端接口        异常 (返回 {0})" -f $r.StatusCode) -ForegroundColor Red
        $issues += '后端接口异常'
    }
} catch {
    Write-Host '  ✗ 后端接口        无响应' -ForegroundColor Red
    $issues += '后端接口无响应'
}

# Redis
$redisOut = docker exec zhuxiang-jiu-redis-1 redis-cli ping 2>$null
if ("$redisOut".Trim() -eq 'PONG') {
    Write-Host '  ✓ Redis 缓存      正常' -ForegroundColor Green
} else {
    Write-Host '  ✗ Redis 缓存      异常' -ForegroundColor Red
    $issues += 'Redis 异常'
}

# 容器总览
$running = @(docker ps --format '{{.Names}}' 2>$null)
$stopped = @(docker ps -a --filter 'status=exited' --format '{{.Names}}' 2>$null)
Write-Host ("  · 运行中容器      {0} 个" -f $running.Count) -ForegroundColor Gray
if ($stopped.Count -gt 0) {
    Write-Host ("  · 已停止容器      {0} 个：{1}" -f $stopped.Count, ($stopped -join '、')) -ForegroundColor DarkYellow
}

# ---------- 2. 主机资源（真实值） ----------
Title '【二】主机资源（Windows 真实数据）'

$cpu = (Get-CimInstance Win32_Processor | Measure-Object -Property LoadPercentage -Average).Average
if ($cpu -ne $null) {
    $cpuColor = if ($cpu -lt 70) { 'Green' } elseif ($cpu -lt 90) { 'Yellow' } else { 'Red' }
    Write-Host ("  CPU 使用率        {0,5:N1} %" -f $cpu) -ForegroundColor $cpuColor
    if ($cpu -ge 90) { $issues += 'CPU 负载过高' }
}

$os = Get-CimInstance Win32_OperatingSystem
$memTotal = [math]::Round($os.TotalVisibleMemorySize / 1MB, 1)
$memFree = [math]::Round($os.FreePhysicalMemory / 1MB, 1)
$memUsedPct = [math]::Round((($memTotal - $memFree) / $memTotal) * 100, 1)
$memColor = if ($memUsedPct -lt 75) { 'Green' } elseif ($memUsedPct -lt 90) { 'Yellow' } else { 'Red' }
Write-Host ("  内存使用率        {0,5:N1} %   (共 {1} GB, 剩 {2} GB)" -f $memUsedPct, $memTotal, $memFree) -ForegroundColor $memColor
if ($memUsedPct -ge 90) { $issues += '内存占用过高' }

foreach ($d in @('C', 'D', 'E')) {
    $drive = Get-PSDrive -Name $d -ErrorAction SilentlyContinue
    if ($drive -and $drive.Used -ne $null) {
        $freeGB = [math]::Round($drive.Free / 1GB, 1)
        $totalGB = [math]::Round(($drive.Used + $drive.Free) / 1GB, 1)
        $freePct = [math]::Round(($drive.Free / ($drive.Used + $drive.Free)) * 100, 1)
        $dColor = if ($freePct -gt 15) { 'Green' } elseif ($freePct -gt 8) { 'Yellow' } else { 'Red' }
        Write-Host ("  {0} 盘剩余         {1,7:N1} GB  / 共 {2} GB  ({3}%)" -f $d, $freeGB, $totalGB, $freePct) -ForegroundColor $dColor
        if ($freePct -le 8) { $issues += "$d 盘空间不足" }
    }
}

# ---------- 3. 监控状态 ----------
Title '【三】监控采集'
$monUrls = @(
    @{ N = '监控面板 Grafana';   U = 'http://127.0.0.1:3000/api/health' },
    @{ N = '指标库 Prometheus';  U = 'http://127.0.0.1:9090/-/healthy' },
    @{ N = '告警台 Alertmanager';U = 'http://127.0.0.1:9093/-/healthy' }
)
foreach ($m in $monUrls) {
    try {
        $r = Invoke-WebRequest -Uri $m.U -UseBasicParsing -TimeoutSec 4
        if ($r.StatusCode -eq 200) { Write-Host ("  ✓ {0,-20} 正常" -f $m.N) -ForegroundColor Green }
        else { Write-Host ("  ! {0,-20} 返回 {1}" -f $m.N, $r.StatusCode) -ForegroundColor Yellow }
    } catch {
        Write-Host ("  ✗ {0,-20} 未启动" -f $m.N) -ForegroundColor Red
        $issues += "$($m.N) 未启动"
    }
}

# ---------- 4. 电源 ----------
Title '【四】电源设置'
$scheme = powercfg /getactivescheme 2>$null
if ($scheme) { Write-Host ("  · 当前电源计划    " + ($scheme -split '\(')[1] -replace '\)','') -ForegroundColor Gray }

# ---------- 结论 ----------
Write-Host ''
Write-Host ('═' * 52) -ForegroundColor Cyan
if ($issues.Count -eq 0) {
    Write-Host '  结论：一切正常，无需处理。' -ForegroundColor Green
} else {
    Write-Host '  结论：发现以下几点需要注意' -ForegroundColor Yellow
    foreach ($i in $issues) { Write-Host "    · $i" -ForegroundColor Yellow }
    Write-Host ''
    Write-Host '  排查方法：在 Trae 里直接说「帮我看看网站为什么不正常」，' -ForegroundColor DarkGray
    Write-Host '  Agent 会按顺序检查日志、端口和容器状态。' -ForegroundColor DarkGray
}
Write-Host ('═' * 52) -ForegroundColor Cyan
Write-Host ''
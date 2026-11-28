<#
  entry_health.ps1 —— 入口巡检（对外探测 + 本机自检，Windows 版）
  依据: 方案 V9.0 表 72-1(W1 验收) 与代码 72-1 的四项口径。
  目标机: i-2zebz5dnx9903xdsbi7m / 39.107.43.149（华东1 杭州）/ Windows Server
  盘位:  D: = d-2ze4q9pyo91zy3qv279t (80 GiB / 5800 IOPS)   应用·缓存·日志·证书
         E: = d-2ze07r378z8p9mw3j5fb (2000 GiB / 50010 IOPS) DB·证据·语料·备份

  对外探测（任何机器可跑）
    1) TLS 证书剩余天数          < 30 天 → 失败
    2) 入口 A /mcp 探测          200/401/403 视为链路通(鉴权失败属正常)
    3) 入口 B 白名单生效         非白名单来源访问 /v1/entry/backend/health 应 403
    4) 站点后端 443 连通         平台 → 站点回调通道（同机部署时为 127.0.0.1 自环自检）
  本机自检（-Local，在平台 ECS 上跑）
    5) D:/E: 存在 + 剩余空间     < 50 GB → 失败
    6) 四项服务 Running          HiveMCP / HiveNginx / postgresql-x64-16 / Memurai
    7) 契约积压                  blackboard(status='queued') > 20 → 失败

  用法:
    powershell -ExecutionPolicy Bypass -File D:\deploy\entry_health.ps1
    powershell -ExecutionPolicy Bypass -File D:\deploy\entry_health.ps1 -Local
#>
param(
    [string]$Domain = "hive.zxjiu.com",
    # 站点后端 zhuxiang-jiu 与平台同机（i-2zebz5dnx9903xdsbi7m），监听 127.0.0.1:8080；
    # 与 02-stack.ps1 的 -SiteIps 默认值保持一致
    [string[]]$SiteIps = @("127.0.0.1", "39.107.43.149"),
    [string]$PgService = "postgresql-x64-16",
    [string]$RedisService = "Memurai",
    [int]$MinFreeGB = 50,
    [int]$QueuedWarn = 20,
    [string]$MetricsFile = "D:\logs\health\latest.prom",
    [switch]$Local
)

$ErrorActionPreference = "Continue"
$fail = 0
$metrics = @()

function Add-Metric {
    param([string]$Line)
    $script:metrics += $Line
}

function Invoke-Probe {
    param([string]$Url, [int]$TimeoutSec = 8)
    try {
        $r = Invoke-WebRequest -Uri $Url -Method Get -TimeoutSec $TimeoutSec -UseBasicParsing -ErrorAction Stop
        return [int]$r.StatusCode
    } catch {
        $resp = $_.Exception.Response
        if ($resp -and $resp.StatusCode) { return [int]$resp.StatusCode }
        return 0
    }
}

function Test-TcpPort {
    param([string]$Target, [int]$Port = 443)
    try {
        return [bool](Test-NetConnection -ComputerName $Target -Port $Port -InformationLevel Quiet -WarningAction SilentlyContinue)
    } catch {
        try { return [bool](Test-Connection -TargetName $Target -TcpPort $Port -Quiet -ErrorAction Stop) }
        catch { return $false }
    }
}

# ---------- 1) 证书剩余天数 ----------
try {
    $req = [Net.HttpWebRequest]::Create("https://$Domain/mcp")
    $req.Timeout = 8000
    $req.AllowAutoRedirect = $false
    try { $resp = $req.GetResponse() } catch { $resp = $_.Exception.InnerException.Response }
    if ($resp -and $req.ServicePoint.Certificate) {
        $days = [int](([datetime]$req.ServicePoint.Certificate.GetExpirationDateString() - (Get-Date)).TotalDays)
        Write-Output "cert_expire_days=$days"
        Add-Metric "cert_expire_days $days"
        if ($days -lt 30) { Write-Output "ALERT 证书 $days 天后到期"; $fail = 1 }
        if ($resp) { $resp.Close() }
    } else {
        Write-Output "WARN 未能读取证书链: $Domain"
        $fail = 1
    }
} catch {
    Write-Output "WARN 证书检查异常: $($_.Exception.Message)"
    $fail = 1
}

# ---------- 2) 入口 A: /mcp 链路 ----------
$code = Invoke-Probe "https://$Domain/mcp"
Write-Output "mcp_probe=$code"
Add-Metric "mcp_probe $code"
if ($code -notin 200, 401, 403) { Write-Output "ALERT 入口 A 不可用: $code"; $fail = 1 }

# ---------- 3) 入口 B: 白名单(非白名单来源, 期望 403) ----------
$codeB = Invoke-Probe "https://$Domain/v1/entry/backend/health"
Write-Output "backend_probe=$codeB"
Add-Metric "backend_probe $codeB"
if ($codeB -eq 0) { Write-Output "ALERT 入口 B 无响应"; $fail = 1 }
elseif ($codeB -ne 403) { Write-Output "WARN 非白名单来源未被拒绝($codeB), 请检查 hive-entry-allow.conf"; $fail = 1 }

# ---------- 4) 站点后端 443 连通性(回调通道; 同机时 127.0.0.1 由 HiveNginx 自己监听, 属自环自检) ----------
foreach ($ip in $SiteIps) {
    $ok = Test-TcpPort -Target $ip -Port 443
    Write-Output "site_callback[$ip]=$([int]$ok)"
    Add-Metric "site_callback_ok{ip=`"$ip`"} $([int]$ok)"
    if (-not $ok) { Write-Output "ALERT 站点回调不可达: ${ip}:443"; $fail = 1 }
}

# ---------- 5~7) 本机自检 ----------
if ($Local) {
    foreach ($letter in @('D', 'E')) {
        $drv = Get-PSDrive -Name $letter -ErrorAction SilentlyContinue
        if (-not $drv) {
            Write-Output "ALERT 磁盘 ${letter}: 不存在"
            Add-Metric "disk_$($letter.ToLower())_free_gb 0"
            $fail = 1
            continue
        }
        $freeGB = [math]::Round($drv.Free / 1GB, 1)
        Write-Output "disk_$($letter.ToLower())_free_gb=$freeGB"
        Add-Metric "disk_$($letter.ToLower())_free_gb $freeGB"
        if ($freeGB -lt $MinFreeGB) {
            Write-Output "ALERT ${letter}: 剩余 ${freeGB} GB < ${MinFreeGB} GB"
            $fail = 1
        }
    }

    foreach ($name in @('HiveMCP', 'HiveNginx', $PgService, $RedisService)) {
        $svc = Get-Service -Name $name -ErrorAction SilentlyContinue
        if (-not $svc) {
            Write-Output "ALERT 服务不存在: $name"
            Add-Metric "service_up{name=`"$name`"} 0"
            $fail = 1
            continue
        }
        $up = [int]($svc.Status -eq 'Running')
        Write-Output "service[$name]=$($svc.Status)"
        Add-Metric "service_up{name=`"$name`"} $up"
        if (-not $up) { Write-Output "ALERT 服务未运行: $name ($($svc.Status))"; $fail = 1 }
    }

    # 契约积压: 从 D:\hive\.env 取 HIVE_PG_DSN, 用 psql.exe 只读查询
    $dsn = $null
    $envFile = 'D:\hive\.env'
    if (Test-Path $envFile) {
        foreach ($line in Get-Content -Path $envFile -ErrorAction SilentlyContinue) {
            if ($line -match '^\s*HIVE_PG_DSN\s*=\s*(.+)$') { $dsn = $Matches[1].Trim().Trim('"'); break }
        }
    }
    $psql = $null
    $cmd = Get-Command psql.exe -ErrorAction SilentlyContinue
    if ($cmd) { $psql = $cmd.Source }
    elseif (Test-Path 'C:\Program Files\PostgreSQL\16\bin\psql.exe') { $psql = 'C:\Program Files\PostgreSQL\16\bin\psql.exe' }

    if (-not $dsn) {
        Write-Output "WARN 未取到 HIVE_PG_DSN，跳过契约积压检查"
    } elseif (-not $psql) {
        Write-Output "WARN 未找到 psql.exe，跳过契约积压检查"
    } else {
        $queued = (& $psql $dsn -tAc "SELECT count(*) FROM blackboard WHERE status='queued'" 2>$null)
        if ($LASTEXITCODE -ne 0 -or -not ($queued -match '^\s*\d+\s*$')) {
            Write-Output "WARN psql 查询失败，跳过契约积压检查"
        } else {
            $queued = [int]$queued.Trim()
            Write-Output "contracts_queued=$queued"
            Add-Metric "contracts_queued $queued"
            if ($queued -gt $QueuedWarn) { Write-Output "ALERT 契约积压 $queued > $QueuedWarn"; $fail = 1 }
        }
    }

    # 指标落盘（替代 Linux 版 pushgateway）
    try {
        $dir = Split-Path -Parent $MetricsFile
        if (-not (Test-Path $dir)) { New-Item -ItemType Directory -Path $dir -Force | Out-Null }
        Set-Content -Path $MetricsFile -Value $metrics -Encoding UTF8
        Write-Output "metrics_file=$MetricsFile"
    } catch {
        Write-Output "WARN 指标落盘失败: $($_.Exception.Message)"
    }
}

if ($fail -eq 0) { Write-Output "RESULT=PASS" } else { Write-Output "RESULT=FAIL" }
exit $fail

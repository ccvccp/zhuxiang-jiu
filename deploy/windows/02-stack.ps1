<#
  02-stack.ps1 —— 目标机 i-2zebz5dnx9903xdsbi7m 的整套落地（Windows Server 版）
  依据: 方案 V9.0 第五十六 / 五十九 / 六十八 / 七十二 章；与 Linux 版的对应关系：
        nginx conf  → 同一份 hive-entry.conf（只换路径与白名单）
        certbot     → win-acme（见 tls\issuance.ps1）
        systemd     → NSSM 注册 Windows 服务
        cron 巡检   → 计划任务 + entry_health.ps1

  本脚本负责（幂等，可重复执行）:
    1. 预检：端口占用 / 目录 / 必需二进制
    2. 安装 nginx 站点配置（含白名单 include 生成、nginx.conf 挂 include）
    3. 防火墙：仅放行 80 / 443 入站
    4. D:\hive\.env 权限收敛（SYSTEM + Administrators）
    5. 注册服务：HiveNginx / HiveMCP
  本脚本不做（需人工或另跑脚本）:
    · 安装 Python / PostgreSQL / Memurai / nginx / win-acme / NSSM 本体
    · 证书签发（跑 deploy\tls\issuance.ps1）
    · 磁盘初始化（跑 deploy\windows\01-disks.ps1）

  用法: powershell -ExecutionPolicy Bypass -File 02-stack.ps1
#>
[CmdletBinding()]
param(
    [string]$Domain = 'hive.zxjiu.com',
    # 入口 B 白名单：站点后端出口 IP。同机部署时 127.0.0.1 足够；
    # 站点在别的 ECS 时把它的固定公网 IP 加进来（可传多次: -SiteIps a,b,c）
    [string[]]$SiteIps = @('127.0.0.1', '39.107.43.149'),
    [string]$AppRoot = 'D:\hive',
    [string]$NginxRoot = 'D:\nginx',
    [string]$CertRoot = 'D:\certs',
    [string]$PgService = 'postgresql-x64-16',
    [string]$RedisService = 'Memurai'
)

$ErrorActionPreference = 'Stop'
$DeployRoot = Split-Path -Parent $PSScriptRoot
$problems = New-Object System.Collections.Generic.List[string]

function Assert-Admin {
    $id = [Security.Principal.WindowsIdentity]::GetCurrent()
    $p = New-Object Security.Principal.WindowsPrincipal($id)
    if (-not $p.IsInRole([Security.Principal.WindowsBuiltinRole]::Administrator)) {
        throw '需要以管理员身份运行'
    }
}

function Save-TextFile([string]$path, [string]$text) {
    $dir = Split-Path -Parent $path
    if (-not (Test-Path -LiteralPath $dir)) { New-Item -ItemType Directory -Path $dir -Force | Out-Null }
    [IO.File]::WriteAllText($path, $text, (New-Object Text.UTF8Encoding($false)))
}

Assert-Admin
Write-Host "== 02-stack.ps1  域名 $Domain  部署根 $DeployRoot =="

# ------------------------------------------------------------ 1. 预检
Write-Host '-- 1/5 预检'
$listen = @()
try {
    $listen = Get-NetTCPConnection -State Listen -ErrorAction Stop |
        Where-Object { $_.LocalPort -in 80, 443, 8100, 8080, 5432, 6379 } |
        Select-Object LocalAddress, LocalPort, OwningProcess
}
catch { Write-Host '   ! 端口盘点失败（不影响后续步骤）' }
if ($listen) {
    $listen | ForEach-Object {
        $proc = (Get-Process -Id $_.OwningProcess -ErrorAction SilentlyContinue).ProcessName
        Write-Host ("   监听 {0}:{1}  pid={2} ({3})" -f $_.LocalAddress, $_.LocalPort, $_.OwningProcess, $proc)
    }
    if ($listen | Where-Object { $_.LocalPort -eq 443 }) {
        Write-Host '   ! 443 已有监听者（历史上该机 443 返回 502，多半是残留反代）。'
        Write-Host '     若它不是本方案要用的 HiveNginx，请先停掉并设为禁用，否则 nginx 起不来。'
    }
    if (-not ($listen | Where-Object { $_.LocalPort -eq 8080 })) {
        Write-Host '   注：8080 未监听 —— 站点后端 zhuxiang-jiu 与本平台同机，需先起它，否则入口 B 一律 502。'
    }
}

foreach ($p in @("$NginxRoot\nginx.exe", "$NginxRoot\conf\nginx.conf")) {
    if (-not (Test-Path -LiteralPath $p)) { $problems.Add("缺少 $p") }
}
foreach ($p in @("$DeployRoot\nginx\hive-entry.conf", "$DeployRoot\windows\run-hive.ps1")) {
    if (-not (Test-Path -LiteralPath $p)) { $problems.Add("缺少 $p（请把 deploy 目录整体拷到 $DeployRoot）") }
}
if (-not (Test-Path -LiteralPath "$AppRoot\venv\Scripts\python.exe")) {
    $problems.Add("缺少 $AppRoot\venv\Scripts\python.exe（先在 $AppRoot 建好 venv 并 pip install -r requirements.txt）")
}
foreach ($svc in @($PgService, $RedisService)) {
    if (-not (Get-Service -Name $svc -ErrorAction SilentlyContinue)) {
        $problems.Add("服务 $svc 不存在（PostgreSQL / Memurai 尚未安装）")
    }
}
if ($problems.Count -gt 0) {
    Write-Host '   ! 前置条件未满足：'
    $problems | ForEach-Object { Write-Host "     - $_" }
    Write-Host '   仍会继续执行可以完成的部分（nginx 配置 / 防火墙 / 权限）。'
}

# ------------------------------------------------------------ 2. nginx 配置
Write-Host '-- 2/5 nginx 站点配置'
$confDir = "$NginxRoot\conf\conf.d"
if (-not (Test-Path -LiteralPath $confDir)) { New-Item -ItemType Directory -Path $confDir -Force | Out-Null }

# 2.1 入口 B 白名单：独立文件，后续只改这一个文件即可，不必动主配置
$allowLines = New-Object System.Collections.Generic.List[string]
$allowLines.Add('# 由 02-stack.ps1 生成 —— 入口 B 允许的来源 IP（站点后端出口 + 本机）')
$allowLines.Add("# 重新生成: 02-stack.ps1 -SiteIps '127.0.0.1','<站点ECS公网IP>'")
foreach ($ip in $SiteIps) { $allowLines.Add("allow $ip;") }
Save-TextFile "$confDir\hive-entry-allow.conf" (($allowLines -join "`r`n") + "`r`n")
Write-Host "   白名单: $($SiteIps -join ', ')"

# 2.2 主配置
$confText = [IO.File]::ReadAllText("$DeployRoot\nginx\hive-entry.conf")
if ($confText -notmatch [regex]::Escape($Domain)) {
    Write-Host "   ! hive-entry.conf 里的域名不是 $Domain，请人工确认"
}
Save-TextFile "$confDir\hive-entry.conf" $confText
Write-Host "   已写入 $confDir\hive-entry.conf"

# 2.3 确保 nginx.conf 载入了 conf.d/*.conf（先备份再改）
$nginxConf = "$NginxRoot\conf\nginx.conf"
$main = [IO.File]::ReadAllText($nginxConf)
if ($main -notmatch 'include\s+conf\.d/\*\.conf\s*;') {
    $stamp = Get-Date -Format 'yyyyMMddHHmmss'
    Copy-Item -LiteralPath $nginxConf -Destination "$nginxConf.bak-$stamp" -Force
    if ($main -match '(?m)^(\s*)include\s+mime\.types\s*;') {
        $main = [regex]::Replace($main, '(?m)^(\s*)include\s+mime\.types\s*;',
            "`$0`r`n`$1include conf.d/*.conf;", 1)
        [IO.File]::WriteAllText($nginxConf, $main, (New-Object Text.UTF8Encoding($false)))
        Write-Host "   已在 nginx.conf 的 mime.types 之后挂上 include conf.d/*.conf;（备份 $nginxConf.bak-$stamp）"
    }
    else {
        Write-Host '   ! 未找到 include mime.types; 锚点，请手工在 http{} 内加一行：include conf.d/*.conf;'
    }
}
else { Write-Host '   nginx.conf 已包含 conf.d/*.conf' }

# 2.4 语法检查（证书未签时必然失败，属预期）
$certPem = "$CertRoot\$Domain\$Domain-chain.pem"
if (Test-Path -LiteralPath $certPem) {
    Push-Location $NginxRoot
    & "$NginxRoot\nginx.exe" -t 2>&1 | Write-Output
    if ($LASTEXITCODE -ne 0) { Write-Host '   ! nginx -t 未通过，先修正配置再启动服务' }
    elseif (Get-Service -Name 'HiveNginx' -ErrorAction SilentlyContinue) {
        & "$NginxRoot\nginx.exe" -s reload
        Write-Host '   已热重载 nginx'
    }
    Pop-Location
}
else {
    Write-Host "   跳过 nginx -t：证书尚未签发（先跑 deploy\tls\issuance.ps1，PEM 落点 $certPem）"
}

# ------------------------------------------------------------ 3. 防火墙
Write-Host '-- 3/5 防火墙'
foreach ($port in 80, 443) {
    $name = "Hive-Entry-$port"
    if (Get-NetFirewallRule -DisplayName $name -ErrorAction SilentlyContinue) {
        Write-Host "   $name 已存在"
    }
    else {
        New-NetFirewallRule -DisplayName $name -Direction Inbound -Protocol TCP `
            -LocalPort $port -Action Allow -Profile Any | Out-Null
        Write-Host "   + $name"
    }
}
# 内部端口不得对公网放行：8100 / 8080 / 5432 / 6379 只监听 127.0.0.1
$risky = @()
try {
    $risky = Get-NetFirewallRule -Direction Inbound -Action Allow -Enabled True -ErrorAction Stop |
        Get-NetFirewallPortFilter -ErrorAction SilentlyContinue |
        Where-Object { $_.LocalPort -in '8100', '8080', '5432', '6379' }
}
catch { }
if ($risky) {
    Write-Host '   ! 存在对内部端口的放行规则，请人工确认并删除（表 68-4 端口策略）：'
    $risky | Select-Object -ExpandProperty InstanceID -Unique | ForEach-Object { Write-Host "     $_" }
}
else { Write-Host '   未发现内部端口被放行' }

# ------------------------------------------------------------ 4. .env 权限
Write-Host '-- 4/5 配置文件'
$envFile = Join-Path $AppRoot '.env'
if (-not (Test-Path -LiteralPath $envFile)) {
    $template = @'
# HiveMCP 运行期配置（由 run-hive.ps1 注入进程环境；禁止提交到 git）
HIVE_ENV=prod
HIVE_MCP_HOST=127.0.0.1
HIVE_MCP_PORT=8100
HIVE_REDIS_URL=redis://127.0.0.1:6379/0
HIVE_PG_DSN=postgresql://hive:<口令>@127.0.0.1:5432/hive
HIVE_ARTIFACT_ROOT=E:\artifacts
HIVE_DOCS_ROOT=E:\docs
HIVE_CONTRACT_SECRET=<随机32字节hex>
HIVE_CN_TOKEN=<入口A Bearer 令牌>
HIVE_SITE_SECRET=<入口B HMAC 共享密钥>
HIVE_TOKEN_CAP=900000
HIVE_CALLS_CAP=80
HIVE_LOG_LEVEL=INFO
'@
    Save-TextFile $envFile $template
    Write-Host "   已生成模板 $envFile（请填真实值，不要提交）"
}
else { Write-Host "   $envFile 已存在，未覆盖" }
& icacls $envFile /inheritance:r /grant:r 'SYSTEM:(F)' 'Administrators:(F)' | Out-Null
Write-Host '   权限已收敛为 SYSTEM + Administrators'

# ------------------------------------------------------------ 5. 服务注册
Write-Host '-- 5/5 服务注册'
$nssm = 'D:\nssm\nssm.exe'
if (-not (Test-Path -LiteralPath $nssm)) {
    Write-Host "   ! 未找到 $nssm，跳过服务注册（下载 nssm 2.24 解压到 D:\nssm 后重跑本步）"
}
else {
    $pwshExe = "$env:SystemRoot\System32\WindowsPowerShell\v1.0\powershell.exe"

    # nginx 用 NSSM 托管，停止方式用控制台方式，避免 nginx -s stop 与 NSSM 抢进程
    if (Get-Service -Name 'HiveNginx' -ErrorAction SilentlyContinue) {
        Write-Host '   HiveNginx 已存在'
    }
    else {
        & $nssm install HiveNginx "$NginxRoot\nginx.exe" | Out-Null
        & $nssm set HiveNginx AppDirectory $NginxRoot | Out-Null
        & $nssm set HiveNginx AppStopMethodConsole 5000 | Out-Null
        & $nssm set HiveNginx Start SERVICE_AUTO_START | Out-Null
        Write-Host '   + HiveNginx'
    }

    if (Get-Service -Name 'HiveMCP' -ErrorAction SilentlyContinue) {
        Write-Host '   HiveMCP 已存在'
    }
    else {
        & $nssm install HiveMCP $pwshExe | Out-Null
        & $nssm set HiveMCP AppParameters "-NoProfile -ExecutionPolicy Bypass -File `"$DeployRoot\windows\run-hive.ps1`"" | Out-Null
        & $nssm set HiveMCP AppDirectory $AppRoot | Out-Null
        & $nssm set HiveMCP AppStdout 'D:\logs\hive.out.log' | Out-Null
        & $nssm set HiveMCP AppStderr 'D:\logs\hive.err.log' | Out-Null
        & $nssm set HiveMCP AppRotateFiles 1 | Out-Null
        & $nssm set HiveMCP AppRotateBytes 10485760 | Out-Null
        & $nssm set HiveMCP AppExit Default Restart | Out-Null
        & $nssm set HiveMCP Start SERVICE_AUTO_START | Out-Null
        $deps = @()
        if (Get-Service -Name $PgService -ErrorAction SilentlyContinue) { $deps += $PgService }
        if (Get-Service -Name $RedisService -ErrorAction SilentlyContinue) { $deps += $RedisService }
        if ($deps.Count -gt 0) { & $nssm set HiveMCP DependOnService @deps | Out-Null }
        Write-Host '   + HiveMCP'
    }
    Write-Host '   服务已注册但不自动启动；先跑 issuance.ps1 签证书，再: nssm start HiveNginx ; nssm start HiveMCP'
}

# ------------------------------------------------------------ 汇总
Write-Host '== 待人工完成 =='
Write-Host "   1) 装二进制: Python 3.11 / nginx(Windows) / PostgreSQL 16 / Memurai / win-acme / nssm"
Write-Host "   2) $envFile 填真实密钥；HIVE_PG_DSN 指向 127.0.0.1:5432；路径用 E:\artifacts / E:\docs"
Write-Host '   3) PostgreSQL: PGDATA = E:\pgsql\data，listen_addresses = 127.0.0.1'
Write-Host '   4) Memurai: 绑定 127.0.0.1:6379，appendonly yes，数据目录 D:\redis'
Write-Host '   5) powershell -File deploy\tls\issuance.ps1  签证书'
Write-Host '   6) nssm start HiveNginx ; nssm start HiveMCP ; powershell -File deploy\entry_health.ps1'

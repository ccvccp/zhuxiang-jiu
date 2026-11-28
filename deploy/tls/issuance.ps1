<#
  issuance.ps1 —— hive.zxjiu.com 证书签发与续期（Windows Server / win-acme）
  对应: 方案 V9.0 代码 68-1 的 Windows 等价实现。与 Linux 版的差异：
        certbot webroot + cron  →  win-acme webroot + 计划任务（win-acme 首签时自动创建）
        /var/www/acme           →  D:\acme（nginx 80 端口的 ACME 目录）
        deploy hook 重载 nginx  →  D:\deploy\reload-nginx.ps1（本脚本生成）
        PEM 落点                →  D:\certs\hive.zxjiu.com\（nginx 直接引用，无需转换）

  前提: 80 端口已放行、hive.zxjiu.com 的 A 记录已指向本机、nginx 已能提供
        http://hive.zxjiu.com/.well-known/acme-challenge/ 静态文件。
  用法: powershell -ExecutionPolicy Bypass -File issuance.ps1
#>
[CmdletBinding()]
param(
    [string]$Domain = 'hive.zxjiu.com',
    [string]$Email = 'admin@zxjiu.com',
    [string]$Wacs = 'D:\win-acme\wacs.exe',
    [string]$Webroot = 'D:\acme',
    [string]$CertRoot = 'D:\certs',
    [string]$NginxRoot = 'D:\nginx',
    [string]$DeployRoot = (Split-Path -Parent $PSScriptRoot),
    [switch]$SkipIssue
)

$ErrorActionPreference = 'Stop'

function Assert-Admin {
    $id = [Security.Principal.WindowsIdentity]::GetCurrent()
    $p = New-Object Security.Principal.WindowsPrincipal($id)
    if (-not $p.IsInRole([Security.Principal.WindowsBuiltinRole]::Administrator)) {
        throw '需要以管理员身份运行'
    }
}

Assert-Admin
Write-Host "== issuance.ps1  域名 $Domain =="

foreach ($d in @($Webroot, $CertRoot, (Join-Path $CertRoot $Domain))) {
    if (-not (Test-Path -LiteralPath $d)) { New-Item -ItemType Directory -Path $d -Force | Out-Null }
}

# ------------------------------------------------------- 重载钩子（证书更新后自动热重载 nginx）
$reload = Join-Path $DeployRoot 'reload-nginx.ps1'
$reloadBody = @"
# 本文件由 issuance.ps1 生成，勿手工改（重跑 issuance.ps1 会覆盖）
# 作用: 证书更新后先 nginx -t 校验，通过才热重载，避免把新证书配错导致整站 502。
`$nginx = '$NginxRoot\nginx.exe'
if (-not (Test-Path -LiteralPath `$nginx)) { Write-Output '未找到 nginx.exe，跳过重载'; exit 0 }
Push-Location '$NginxRoot'
try {
    & `$nginx -t 2>&1 | Write-Output
    if (`$LASTEXITCODE -eq 0) { & `$nginx -s reload; Write-Output 'nginx 已热重载' }
    else { Write-Output 'nginx -t 未通过，已中止重载（旧证书继续生效）'; exit 1 }
}
finally { Pop-Location }
"@
[IO.File]::WriteAllText($reload, $reloadBody, (New-Object Text.UTF8Encoding($false)))
Write-Host "重载钩子: $reload"

if (-not (Test-Path -LiteralPath $Wacs)) {
    throw "未找到 win-acme: $Wacs（下载 win-acme 解压到 D:\win-acme 后重跑）"
}

# ------------------------------------------------------- 首签（webroot，不断服）
if ($SkipIssue) {
    Write-Host '已指定 -SkipIssue，跳过签发'
}
else {
    Write-Host '-- 首签（HTTP-01 / webroot）'
    $wacsArgs = @(
        '--target', 'manual',
        '--host', $Domain,
        '--validation', 'webroot',
        '--webroot', $Webroot,
        '--store', 'pemfiles',
        '--pemfilespath', (Join-Path $CertRoot $Domain),
        '--installation', 'none',
        '--accepttos',
        '--emailaddress', $Email,
        '--script', 'powershell.exe',
        '--scriptparameters', "-NoProfile -ExecutionPolicy Bypass -File `"$reload`"",
        '--verbose'
    )
    & $Wacs @wacsArgs
    if ($LASTEXITCODE -ne 0) {
        Write-Host '签发未成功。常见原因：'
        Write-Host '  · 80 端口未放行，或 80 被 IIS 占用（需停 IIS 或改用 --validation selfhosting）'
        Write-Host "  · $Domain 的 A 记录尚未指向本机公网 IP"
        Write-Host "  · $Webroot 未被 nginx 的 /.well-known/acme-challenge/ 暴露"
        exit 1
    }
}

# ------------------------------------------------------- 校验产物 + 续期任务
Write-Host '-- 产物'
$pemDir = Join-Path $CertRoot $Domain
Get-ChildItem -LiteralPath $pemDir -Filter '*.pem' |
    Select-Object Name, Length, LastWriteTime | Format-Table -AutoSize | Out-String | Write-Host

$full = Join-Path $pemDir "$Domain-chain.pem"
$key = Join-Path $pemDir "$Domain-key.pem"
if (-not (Test-Path -LiteralPath $full) -or -not (Test-Path -LiteralPath $key)) {
    Write-Host "! 未找到 $full / $key"
    Write-Host '  请确认 win-acme 的 pemfiles 存储命名（不同版本后缀为 -chain.pem / -crt.pem），'
    Write-Host "  并把 D:\nginx\conf\conf.d\hive-entry.conf 的 ssl_certificate 指到实际文件。"
    exit 1
}
Write-Host "证书: $full"
Write-Host "私钥: $key"

$task = Get-ScheduledTask -TaskName 'win-acme renew*' -ErrorAction SilentlyContinue
if ($task) {
    Write-Host "续期任务: $($task.TaskName -join ', ')（win-acme 首签时自动创建，默认每日检查）"
}
else {
    Write-Host '! 未发现 win-acme 续期计划任务，请用 wacs.exe 交互界面补建，或手工加计划任务：'
    Write-Host "  $Wacs --renew --baseuri https://acme-v02.api.letsencrypt.org/"
}

Write-Host '-- 下一步'
Write-Host '  1) nginx -t && nginx -s reload（或 02-stack.ps1 自动重载）'
Write-Host '  2) powershell -File deploy\entry_health.ps1 -Domain ' + $Domain

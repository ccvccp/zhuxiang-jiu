# ============================================================
# 临时使用 Node 22 LTS 执行命令
# 用途: 系统默认 Node 是 v26(current), taro 等工具链对非 LTS 可能不兼容
#       本脚本只在当前进程内把 Node 22 放到 PATH 最前, 不改系统环境
# 用法(命令整体加引号, 避免 -v 之类参数被 PowerShell 吞掉):
#   .\scripts\with-node22.ps1 "node -v"
#   .\scripts\with-node22.ps1 "npm -v"
#   .\scripts\with-node22.ps1 "npm run build:weapp"
#   .\scripts\with-node22.ps1 "npx taro build --type weapp"
# ============================================================
param(
    [Parameter(Mandatory = $true, Position = 0)]
    [string]$Command
)

$Node22 = 'D:\tools\nodejs-22'

if (-not (Test-Path (Join-Path $Node22 'node.exe'))) {
    Write-Host "未找到 Node 22: $Node22" -ForegroundColor Red
    Write-Host '请先安装到该目录, 或修改脚本里的 $Node22 路径。' -ForegroundColor Red
    exit 1
}

$env:PATH = $Node22 + ';' + $env:PATH
$ver = (& (Join-Path $Node22 'node.exe') --version)
Write-Host "[node22] $ver" -ForegroundColor Cyan

& cmd /c $Command
exit $LASTEXITCODE
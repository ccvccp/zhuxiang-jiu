# ============================================================
# 本机监控栈一键启动脚本
# 用途: 启动/停止/查看 Prometheus + Grafana + node-exporter + redis-exporter + Alertmanager
# 用法:
#   .\start-monitoring-local.ps1            # 启动
#   .\start-monitoring-local.ps1 -Stop      # 停止
#   .\start-monitoring-local.ps1 -Status    # 只看状态
# 说明: 必须用本项目根目录的 compose 文件; 项目名固定为 zhuxiang-monitoring
#       不要加 -v 参数, 否则历史指标数据会被清空
# ============================================================
param(
    [switch]$Stop,
    [switch]$Status
)

$ErrorActionPreference = 'Stop'
$ProjectRoot = 'D:\网站架构设计'
$ProjectName = 'zhuxiang-monitoring'
$ComposeArgs = @(
    'compose',
    '-p', $ProjectName,
    '-f', 'docker-compose.monitoring.yml',
    '-f', 'docker-compose.monitoring.override.yml'
)
$Services = @('redis','redis-exporter','node-exporter','prometheus','alertmanager','grafana')

Set-Location $ProjectRoot

Write-Host '=== 检查 Docker ===' -ForegroundColor Cyan
try {
    $v = docker version --format '{{.Server.Version}}' 2>&1
    if ($LASTEXITCODE -ne 0) { throw $v }
    Write-Host "Docker 正常 (Server $v)" -ForegroundColor Green
} catch {
    Write-Host "Docker 未运行, 请先启动 Docker Desktop 再执行本脚本。" -ForegroundColor Red
    exit 1
}

function Show-Status {
    Write-Host ''
    Write-Host '=== 当前状态 ===' -ForegroundColor Cyan
    docker ps -a --filter "label=com.docker.compose.project=$ProjectName" `
        --format "table {{.Names}}`t{{.Status}}`t{{.Ports}}"
    Write-Host ''
    Write-Host '=== 访问地址 ===' -ForegroundColor Cyan
    Write-Host '  Grafana       http://localhost:3000   (admin / admin)'
    Write-Host '  Prometheus    http://localhost:9090'
    Write-Host '  Alertmanager  http://localhost:9093'
    Write-Host '  node 指标     http://localhost:9100/metrics'
}

if ($Status) { Show-Status; exit 0 }

if ($Stop) {
    Write-Host '=== 停止监控栈（保留数据） ===' -ForegroundColor Yellow
    docker @ComposeArgs stop
    Write-Host '已停止。数据卷保留, 再次启动不会丢历史指标。' -ForegroundColor Green
    exit 0
}

Write-Host '=== 启动监控栈 ===' -ForegroundColor Cyan
docker @ComposeArgs up -d @Services
if ($LASTEXITCODE -ne 0) {
    Write-Host '启动失败, 请把上面的报错发给助手。' -ForegroundColor Red
    exit 1
}

Write-Host ''
Write-Host '等待组件就绪...' -ForegroundColor Yellow
Start-Sleep -Seconds 15

Write-Host ''
Write-Host '=== 健康检查 ===' -ForegroundColor Cyan
$checks = @(
    @{ Name = 'Grafana';      Url = 'http://127.0.0.1:3000/api/health' },
    @{ Name = 'Prometheus';   Url = 'http://127.0.0.1:9090/-/healthy' },
    @{ Name = 'Alertmanager'; Url = 'http://127.0.0.1:9093/-/healthy' },
    @{ Name = 'node-exporter';Url = 'http://127.0.0.1:9100/metrics' },
    @{ Name = 'redis-exporter';Url = 'http://127.0.0.1:9121/metrics' }
)
$allOk = $true
foreach ($c in $checks) {
    try {
        $r = Invoke-WebRequest -Uri $c.Url -UseBasicParsing -TimeoutSec 8
        if ($r.StatusCode -eq 200) {
            Write-Host ("  {0,-16} OK" -f $c.Name) -ForegroundColor Green
        } else {
            Write-Host ("  {0,-16} HTTP {1}" -f $c.Name, $r.StatusCode) -ForegroundColor Yellow
            $allOk = $false
        }
    } catch {
        Write-Host ("  {0,-16} 不可达" -f $c.Name) -ForegroundColor Red
        $allOk = $false
    }
}

Show-Status

if ($allOk) {
    Write-Host ''
    Write-Host '全部组件正常。' -ForegroundColor Green
} else {
    Write-Host ''
    Write-Host '部分组件异常, 执行 docker logs <容器名> 查看原因。' -ForegroundColor Yellow
}
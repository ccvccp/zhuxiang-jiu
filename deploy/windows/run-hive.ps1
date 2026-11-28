<#
  run-hive.ps1 —— HiveMCP 平台服务启动包装（由 NSSM 以 Windows 服务方式拉起的入口）

  作用: 从 D:\hive\.env 读取 KEY=VALUE 注入"当前进程"环境变量，再启动 hive.server。
  为什么不用 NSSM 的 AppEnvironmentExtra: 密钥写进注册表不便轮换，也不便审计。
  纪律:
    · 变量名必须匹配 ^[A-Z_][A-Z0-9_]*$ 才接受，值一律原样注入，不做任何展开
      （不使用 Invoke-Expression / 不做变量插值）——外部文件不得被当成代码执行。
    · 密钥不进命令行、不写日志：只经进程环境交给 Python（settings.py 只读 os.environ）。
    · 缺 .env 或虚拟环境即退出非 0，由 NSSM 记录失败，绝不带病启动。
#>
$ErrorActionPreference = 'Stop'

$Hive = 'D:\hive'
$envFile = Join-Path $Hive '.env'
$py = Join-Path $Hive 'venv\Scripts\python.exe'

if (-not (Test-Path -LiteralPath $envFile)) {
    [Console]::Error.WriteLine("缺少配置文件 $envFile，拒绝启动")
    exit 2
}
if (-not (Test-Path -LiteralPath $py)) {
    [Console]::Error.WriteLine("缺少虚拟环境 $py，拒绝启动")
    exit 3
}

Get-Content -LiteralPath $envFile -Encoding UTF8 | ForEach-Object {
    $line = $_.Trim()
    if (-not $line -or $line.StartsWith('#')) { return }
    $i = $line.IndexOf('=')
    if ($i -lt 1) { return }
    $k = $line.Substring(0, $i).Trim()
    $v = $line.Substring($i + 1).Trim()
    if ($k -notmatch '^[A-Z_][A-Z0-9_]*$') {
        [Console]::Error.WriteLine("忽略非法变量名: $k")
        return
    }
    [Environment]::SetEnvironmentVariable($k, $v, 'Process')
}

# 日志立刻落盘，避免服务方式运行时 stdout 缓冲导致日志滞后
[Environment]::SetEnvironmentVariable('PYTHONUNBUFFERED', '1', 'Process')
[Environment]::SetEnvironmentVariable('PYTHONIOENCODING', 'utf-8', 'Process')

Set-Location -LiteralPath $Hive
& $py -m hive.server
exit $LASTEXITCODE

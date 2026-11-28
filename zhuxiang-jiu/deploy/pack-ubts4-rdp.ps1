﻿﻿﻿# 本地打包器: deploy/tmp/ubts4 的 7 个文件 -> 一个自解包 PS1, 经 RDP 拖到 ECS 执行。
#
# 为什么是 base64 内联而不是 scp:
#   ecs8147 未开 OpenSSH Server。仓库里既有的两条本地->远端通道都指向 Linux 源站
#   47.236.61.117(consistency-check.ps1 的 scp、push-redis-export.ps1 的 ssh+base64),
#   对 Windows ECS 不可用; deploy/ecs8147-*.ps1 全是在 ECS 本机跑的(探 127.0.0.1)。
#   故沿用 push-redis-export.ps1 的 base64 内联姿势, 只把载体从 ssh 换成 RDP 拖文件。
#
# 安全:
#   - 不含任何 IP / 口令 / token(禁止项②); 生成物里只有 base64 与 D:\ubts 下的相对路径。
#   - 相对路径过白名单校验: 拒绝绝对路径与 "..", resolve 后必须仍在 tmp\ubts4 内(禁止项⑧)。
#   - 源文件缺失 / 空文件 / 读不出即中止, 不产出半成品包(强制项③ fail-closed)。
#   - 生成物在覆盖 gpu_sentinel.py / ops/train_ctl.py 前先备份并打印备份路径(强制项④)。
#   - 生成物逐个比对 SHA256 + 字节数, 任一不符即 UNPACK-FAILED 退出 2, 不谎报成功。
#
# 用法(本机):
#   powershell -NoProfile -ExecutionPolicy Bypass -File deploy\pack-ubts4-rdp.ps1
#   -> 产出 deploy\tmp\ubts4-unpack.ps1, 用 RDP 拖到 ECS 的 C:\tmp8147\ 再执行。
$ErrorActionPreference = 'Stop'

$SRC = Join-Path $PSScriptRoot 'tmp\ubts4'
$OUT = Join-Path $PSScriptRoot 'tmp\ubts4-unpack.ps1'

# 相对路径两侧必须逐字一致: ECS 的 D:\ubts 是 AutoDL /root/autodl-tmp/ubts 的镜像源,
# train_ctl.cmd_push 用同一条 rel 同时算 safe_local() 与 safe_remote()。
$files = @(
    'gpu_sentinel.py',
    'ops\train_ctl.py',
    'autodl\train_env.sh',
    'autodl\train_lora.sh',
    'train\job_lora_qwen25vl3b.json',
    'train\datasets\dataset_info.json',
    'train\datasets\zxj_smoke_synthetic.jsonl'
)

if (-not (Test-Path -LiteralPath $SRC -PathType Container)) {
    Write-Host "!! 源目录不存在: $SRC"
    exit 1
}

$srcRoot = (Resolve-Path -LiteralPath $SRC).Path
$entries = @()
foreach ($rel in $files) {
    if ([IO.Path]::IsPathRooted($rel) -or (($rel -split '[\\/]') -contains '..')) {
        Write-Host "!! 非法相对路径(绝对路径或含 '..'): $rel"
        exit 1
    }
    $p = Join-Path $SRC $rel
    if (-not (Test-Path -LiteralPath $p -PathType Leaf)) {
        Write-Host "!! 源文件缺失, 拒绝打包: $p"
        exit 1
    }
    $rp = (Resolve-Path -LiteralPath $p).Path
    if (-not $rp.StartsWith($srcRoot + [IO.Path]::DirectorySeparatorChar)) {
        Write-Host "!! 路径逃逸出 $SRC : $rel"
        exit 1
    }
    $bytes = [IO.File]::ReadAllBytes($p)
    if ($bytes.Length -eq 0) {
        Write-Host "!! 空文件, 拒绝打包: $rel"
        exit 1
    }
    $entries += [pscustomobject]@{
        Rel = $rel
        B64 = [Convert]::ToBase64String($bytes)
        Sha = (Get-FileHash -LiteralPath $p -Algorithm SHA256).Hash.ToLower()
        Len = $bytes.Length
    }
}

$sb = New-Object Text.StringBuilder

[void]$sb.AppendLine(@'
# ubts4 自解包脚本 —— 由 deploy/pack-ubts4-rdp.ps1 生成, 勿手改(改了 SHA256 校验必失败)。
# 投递: RDP 拖本文件到 ECS 的 C:\tmp8147\ubts4-unpack.ps1 (与 ecs8147-syncimg.ps1 同一暂存目录约定)
# 执行(在 ECS 上, 顺序不能换):
#   schtasks /End /TN "GPU Sentinel"
#   powershell -NoProfile -ExecutionPolicy Bypass -File C:\tmp8147\ubts4-unpack.ps1
#   C:\Python312\python.exe -m py_compile D:\ubts\gpu_sentinel.py D:\ubts\ops\train_ctl.py
#   C:\Python312\python.exe D:\ubts\ops\train_ctl.py list
#   schtasks /Run /TN "GPU Sentinel"
param([switch]$Force)
$ErrorActionPreference = 'Stop'
$ROOT = 'D:\ubts'
$Bad  = @()
'@)

[void]$sb.AppendLine("# generated: $((Get-Date).ToString('u'))  source: deploy/tmp/ubts4  files: $($entries.Count)")

[void]$sb.AppendLine(@'

# --- 闸门: 哨兵在跑时不覆盖 gpu_sentinel.py(强制项③ fail-closed) ---
$q = ''
try {
    $ErrorActionPreference = 'Continue'
    $q = (schtasks /Query /TN 'GPU Sentinel' /V /FO LIST 2>$null | Out-String)
} finally { $ErrorActionPreference = 'Stop' }
if ($q -match '(?m)^\s*(Status|状态)\s*:.*$') { Write-Host ('sentinel task -> ' + $Matches[0].Trim()) }
if ($q -match 'Running|正在运行') {
    if (-not $Force) {
        Write-Host '!! GPU Sentinel 仍在运行, 拒绝覆盖。先执行: schtasks /End /TN "GPU Sentinel"  (确认已停后重跑; -Force 可跳过本闸门)'
        exit 1
    }
    Write-Host 'WARN: -Force 已指定, 在哨兵运行中覆盖文件'
}

# --- 强制项④: 覆盖式落盘前先备份, 并把备份路径打印出来(回滚靠它) ---
$stamp = Get-Date -Format 'yyyyMMdd-HHmmss'
foreach ($b in @('gpu_sentinel.py', 'ops\train_ctl.py')) {
    $p = Join-Path $ROOT $b
    if (Test-Path -LiteralPath $p) {
        $bak = "$p.bak-$stamp"
        Copy-Item -LiteralPath $p -Destination $bak -Force
        Write-Host "BACKUP $b -> $bak"
    }
}

foreach ($d in @('ops', 'autodl', 'train\datasets')) {
    New-Item -ItemType Directory -Force -Path (Join-Path $ROOT $d) | Out-Null
}

function Write-Entry([string]$Rel, [string]$B64, [string]$Sha, [int]$Len) {
    if ([IO.Path]::IsPathRooted($Rel) -or (($Rel -split '[\\/]') -contains '..')) { throw "illegal rel path: $Rel" }
    $p = Join-Path $ROOT $Rel
    [IO.File]::WriteAllBytes($p, [Convert]::FromBase64String($B64))
    $h = (Get-FileHash -LiteralPath $p -Algorithm SHA256).Hash.ToLower()
    $n = (Get-Item -LiteralPath $p).Length
    if ($h -ne $Sha -or $n -ne $Len) {
        Write-Host "!! MISMATCH $Rel got=$($h.Substring(0,12))/$n expect=$($Sha.Substring(0,12))/$Len"
        $script:Bad += $Rel
    } else {
        Write-Host "OK $Rel $($h.Substring(0,12)) $n"
    }
}

'@)

foreach ($e in $entries) {
    [void]$sb.AppendLine("Write-Entry '$($e.Rel)' '$($e.B64)' '$($e.Sha)' $($e.Len)")
}

[void]$sb.AppendLine(@'

if ($Bad.Count -gt 0) {
    Write-Host ('UNPACK-FAILED: ' + ($Bad -join ', ') + '  —— 用上面打印的 .bak-<stamp> 回滚, 不要启哨兵')
    exit 2
}
Write-Host 'UNPACK-DONE'
Write-Host 'next: C:\Python312\python.exe -m py_compile D:\ubts\gpu_sentinel.py D:\ubts\ops\train_ctl.py'
Write-Host 'next: C:\Python312\python.exe D:\ubts\ops\train_ctl.py list'
Write-Host 'next: schtasks /Run /TN "GPU Sentinel"'
'@)

# UTF-8 带 BOM: 生成物含中文注释, PS5 无 BOM 会按 ANSI 误读
[IO.File]::WriteAllText($OUT, $sb.ToString(), (New-Object Text.UTF8Encoding($true)))

Write-Host "生成: $OUT  ($((Get-Item -LiteralPath $OUT).Length) bytes)"
Write-Host ''
Write-Host '本地清单(与 ECS 上 Write-Entry 打印的 OK 行逐一对照):'
foreach ($e in $entries) {
    Write-Host ('  {0,-40} {1,7} bytes  {2}' -f $e.Rel, $e.Len, $e.Sha.Substring(0, 12))
}
$sum = ($entries | Measure-Object -Property Len -Sum).Sum
Write-Host ('  {0,-40} {1,7} bytes  合计' -f '', $sum)
Write-Host ''
Write-Host 'RDP 投递: 把这个 .ps1 拖进 ECS 会话, 存为 C:\tmp8147\ubts4-unpack.ps1'
Write-Host 'PACK-DONE'

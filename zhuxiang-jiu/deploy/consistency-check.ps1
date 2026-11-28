﻿﻿﻿﻿﻿﻿﻿﻿﻿﻿﻿﻿﻿﻿﻿﻿﻿﻿﻿﻿﻿﻿﻿﻿﻿﻿﻿﻿﻿﻿﻿﻿﻿﻿﻿﻿﻿﻿﻿﻿﻿# 双端一致性巡检(进化清单 A 组固化)
# 用法: powershell -File consistency-check.ps1
# 流程: 海外 ssh 探测 + ECS 云助手探测 -> 本地比对 -> PASS/DRIFT 报告
$ErrorActionPreference = 'Stop'
$DEP = Split-Path -Parent $MyInvocation.MyCommand.Path
$env:ALIYUN_AK_ID = [Environment]::GetEnvironmentVariable('ALIYUN_AK_ID', 'User')
$env:ALIYUN_AK_SECRET = [Environment]::GetEnvironmentVariable('ALIYUN_AK_SECRET', 'User')
if (-not $env:ALIYUN_AK_ID) { throw 'AK 未配置(用户级环境变量)' }

function Parse-KV([string]$text) {
    $m = @{}
    foreach ($line in ($text -split "`n")) {
        if ($line -match '^\s*(\w+)=(\S+)') { $m[$Matches[1]] = $Matches[2] }
    }
    return $m
}

Write-Host '===== [1/2] 海外探测 ====='
scp -o BatchMode=yes -o ConnectTimeout=15 "$DEP\consistency-probe-overseas.sh" root@47.236.61.117:/tmp/cc-probe.sh
$ovRaw = ssh -o BatchMode=yes -o ConnectTimeout=15 root@47.236.61.117 "sed -i 's/\r//g' /tmp/cc-probe.sh; bash /tmp/cc-probe.sh"
$ov = Parse-KV ($ovRaw -join "`n")
$ov.Keys | Sort-Object | ForEach-Object { Write-Host ("  海外 $_=" + $ov[$_]) }

Write-Host '===== [2/2] ECS 探测(云助手) ====='
$rpc = @'
param()
$f = "d:\网站架构设计\zhuxiang-jiu\deploy\aliyun-ecs-rpc.ps1"
'@
# 直接调用 helper Send 并抓取真实 InvokeId(E3: 禁止臆造)
$sendOut = powershell -NoProfile -ExecutionPolicy Bypass -File "$DEP\aliyun-ecs-rpc.ps1" Send -CommandFile "$DEP\consistency-probe-ecs.ps1" -CommandName ccprobe
$invokeId = $null
foreach ($l in $sendOut) {
    if ("$l" -match 'InvokeId:\s*(t-\S+)') { $invokeId = $Matches[1] }
}
if (-not $invokeId) { throw "未取得 InvokeId: $($sendOut -join ' ')" }
Write-Host ("  InvokeId: " + $invokeId)
Start-Sleep -Seconds 25
$invOut = powershell -NoProfile -ExecutionPolicy Bypass -File "$DEP\aliyun-ecs-rpc.ps1" Invoke -InvokeId $invokeId
$ecs = Parse-KV ($invOut -join "`n")
$ecs.Keys | Sort-Object | ForEach-Object { Write-Host ("  ECS  $_=" + $ecs[$_]) }

Write-Host ''
Write-Host '===== 一致性比对 ====='
$drift = 0
foreach ($k in @('api_total', 'api_local', 'api_ext', 'imgs', 'idx_mark', 'app_v', 'redis_products')) {
    $a = $ov[$k]; $b = $ecs[$k]
    if ($a -eq $null) { $a = '?' }
    if ($b -eq $null) { $b = '?' }
    $tag = if ("$a" -eq "$b") { 'PASS' } else { $drift++; 'DRIFT' }
    Write-Host ("  [{0}] {1}: 海外={2} ECS={3}" -f $tag, $k, $a, $b)
}
# 绝对阈值: 外链图必须为 0; 零库存商品必须为 0(2026-10-19 45°库存事故入列)
foreach ($side in @('海外', 'ECS')) {
    $m = if ($side -eq '海外') { $ov } else { $ecs }
    if ($m['api_ext'] -ne $null -and $m['api_ext'] -ne '0') {
        Write-Host ("  [DRIFT] {0} 存在外链图 {1} 张(必须为 0)" -f $side, $m['api_ext']); $drift++
    }
    if ($m['stock_zero'] -ne $null -and $m['stock_zero'] -ne '0') {
        Write-Host ("  [DRIFT] {0} 存在零库存商品 {1} 款(必须为 0, 处置见库存修复变更摘要)" -f $side, $m['stock_zero']); $drift++
    }
}
Write-Host ''
if ($drift -eq 0) { Write-Host 'RESULT: PASS 双端一致' -ForegroundColor Green }
else { Write-Host ("RESULT: DRIFT x{0} 详见上方, 对照进化检查清单 A 组处置" -f $drift) -ForegroundColor Red }

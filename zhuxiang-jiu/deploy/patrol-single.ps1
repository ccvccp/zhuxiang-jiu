﻿﻿﻿﻿﻿﻿﻿﻿﻿﻿﻿﻿﻿﻿﻿﻿﻿﻿﻿﻿﻿﻿﻿﻿﻿﻿﻿﻿﻿﻿﻿﻿﻿﻿﻿﻿﻿﻿﻿# 竹香酒单端巡检(78号 T2.1, 2026-10-20)
# 背景: 设计文档「库存巡检计划.md」中的 fa991160 双端巡检任务经三机实测(本地schtasks/ECS云助手/海外crontab)查无——从未落地;
#       海外 47.236.61.117 于 2026-11-11 到期退役, 单端(ECS)为常态。本脚本接替该设计, 落地为真实巡检能力。
# 内容: A6 单端预案(进化检查清单) + 业务键面探测 + 绝对阈值(外链图=0/零库存=0)
# 用法: powershell -File patrol-single.ps1
# 定时: schtasks /create /tn "竹香酒单端巡检" /tr "powershell -NoProfile -ExecutionPolicy Bypass -File <本脚本绝对路径>" /sc daily /st 08:30
$ErrorActionPreference = 'Continue'
$DEP = Split-Path -Parent $MyInvocation.MyCommand.Path
$env:ALIYUN_AK_ID = [Environment]::GetEnvironmentVariable('ALIYUN_AK_ID', 'User')
$env:ALIYUN_AK_SECRET = [Environment]::GetEnvironmentVariable('ALIYUN_AK_SECRET', 'User')
if (-not $env:ALIYUN_AK_ID) { Write-Host '[FATAL] AK 未配置(用户级环境变量)'; exit 1 }
$drift = 0

function Parse-KV([string]$text) {
    $m = @{}
    foreach ($line in ($text -split "`n")) {
        if ($line -match '^\s*(\w+)=(\S+)') { $m[$Matches[1]] = $Matches[2] }
    }
    return $m
}

Write-Host '===== [1/4] A6 单端存活探针(ECS) ====='
$alive = @'
$ErrorActionPreference = 'Continue'
Write-Host ("health=" + (curl.exe -s -o NUL -w "%{http_code}" -H "Host: zyjiu.com" --max-time 10 http://127.0.0.1/api/decision/health))
$svc = Get-Service backend8147 -ErrorAction SilentlyContinue
Write-Host ("backend8147=" + ($(if ($svc) { $svc.Status } else { 'NOT-FOUND' })))
Set-Location C:\nginx
$nginxT = & C:\nginx\nginx.exe -t 2>&1
Write-Host ("nginx_test=" + ($(if ($LASTEXITCODE -eq 0) { 'ok' } else { 'fail' })))
$r = & C:\redis\redis-cli.exe KEYS 'zhuxiang:*' 2>$null
Write-Host ("redis_products=" + (@($r).Count))
'@
$tmpAlive = Join-Path $env:TEMP "patrol-alive-$(Get-Random).ps1"
Set-Content $tmpAlive $alive -Encoding UTF8
$sendOut = powershell -NoProfile -ExecutionPolicy Bypass -File "$DEP\aliyun-ecs-rpc.ps1" Send -CommandFile $tmpAlive -CommandName patrol-alive
$invokeId = $null
foreach ($l in $sendOut) { if ("$l" -match 'InvokeId:\s*(t-\S+)') { $invokeId = $Matches[1] } }
if (-not $invokeId) { Write-Host '[FATAL] 云助手 Send 失败'; Remove-Item $tmpAlive -Force; exit 1 }
Start-Sleep -Seconds 12
$invOut = powershell -NoProfile -ExecutionPolicy Bypass -File "$DEP\aliyun-ecs-rpc.ps1" Invoke -InvokeId $invokeId
Remove-Item $tmpAlive -Force
$aliveMap = Parse-KV ($invOut -join "`n")
foreach ($k in @('health', 'backend8147', 'nginx_test', 'redis_products')) {
    Write-Host ("  $k = " + $aliveMap[$k])
}
if ($aliveMap['health'] -ne '200') { Write-Host '  [DRIFT] decision/health 非 200'; $drift++ }
if ($aliveMap['backend8147'] -ne 'Running') { Write-Host '  [DRIFT] backend8147 服务非 Running'; $drift++ }
if ($aliveMap['nginx_test'] -ne 'ok') { Write-Host '  [DRIFT] nginx -t 失败'; $drift++ }
if ([int]$aliveMap['redis_products'] -lt 100000) { Write-Host '  [DRIFT] Redis zhuxiang:* 键数 <10万(主库可疑)'; $drift++ }

Write-Host '===== [2/4] 业务键面探测(ECS, 复用 consistency-probe-ecs) ====='
$sendOut = powershell -NoProfile -ExecutionPolicy Bypass -File "$DEP\aliyun-ecs-rpc.ps1" Send -CommandFile "$DEP\consistency-probe-ecs.ps1" -CommandName patrol-kv
$invokeId = $null
foreach ($l in $sendOut) { if ("$l" -match 'InvokeId:\s*(t-\S+)') { $invokeId = $Matches[1] } }
if (-not $invokeId) { Write-Host '[FATAL] 云助手 Send 失败'; exit 1 }
Start-Sleep -Seconds 20
$invOut = powershell -NoProfile -ExecutionPolicy Bypass -File "$DEP\aliyun-ecs-rpc.ps1" Invoke -InvokeId $invokeId
$ecs = Parse-KV ($invOut -join "`n")
foreach ($k in @('api_total', 'api_local', 'imgs', 'idx_mark', 'app_v', 'redis_products')) {
    Write-Host ("  $k = " + $ecs[$k])
}

Write-Host '===== [2.5/4] 竹盾 registry 新鲜度(zhudun:stats, T3.2) ====='
$zdOut = & python -c "import redis; r = redis.Redis.from_url('redis://localhost:6379/0', socket_timeout=2, socket_connect_timeout=2); lr = r.get('zhudun:index:last_run'); s = r.hgetall('zhudun:stats'); print((lr or b'').decode()[:19] or 'NEVER'); print('; '.join('%s=%s' % (k.decode(), v.decode()) for k, v in s.items()) or 'STATS-EMPTY')" 2>$null
$zdLast = ($zdOut | Select-Object -First 1)
$zdStats = ($zdOut | Select-Object -Skip 1 -First 1)
Write-Host "  zhudun:last_run = $zdLast"
Write-Host "  zhudun:stats = $zdStats"
if ($zdLast -eq 'NEVER' -or [string]::IsNullOrEmpty($zdLast)) {
    Write-Host '  [WARN] zhudun 从未运行——建议: python agent-infra/zhudun/cli.py index 重建资产图谱'
} else {
    try {
        $ageDays = ((Get-Date) - [datetime]$zdLast).TotalDays
        if ($ageDays -gt 14) {
            Write-Host ("  [WARN] registry 已 {0:N0} 天未全链重建(>14)——建议跑 zhudun index 刷新资产图谱" -f $ageDays)
        } else {
            Write-Host ("  [PASS] registry 新鲜度 {0:N1} 天(阈值 14 天)" -f $ageDays)
        }
    } catch {
        Write-Host '  [WARN] last_run 解析失败——检查 zhudun:stats 键'
    }
}

Write-Host '===== [2.6/4] bugfix 学习回路只读断言(设计文档 §9.5, 熔断 F4/F1) ====='
# 只读: verify_isolation() + accuracy() 都不写库不写文件; tampered 是唯一硬熔断项。
# 探针自身失败只 WARN —— 本脚本 L11 已强依赖 ALIYUN AK, 本地段不得反过来拖垮 ECS 巡检。
$bfBackend = Join-Path (Split-Path -Parent $DEP) 'backend'
Push-Location $bfBackend
try {
    $bfOut = & python -c "from services import bugfix_rules_service as r; iso = r.verify_isolation(); acc = r.accuracy(limit_wrong=1); print('tampered=%s' % iso.get('tampered')); print('accuracy=%s' % acc.get('accuracy')); print('judged=%s' % acc.get('judged'))" 2>$null
    $bf = Parse-KV ($bfOut -join "`n")
    Write-Host ("  isolation.tampered = " + $bf['tampered'])
    Write-Host ("  accuracy = " + $bf['accuracy'] + " (judged=" + $bf['judged'] + ")")
    if ([string]::IsNullOrEmpty($bf['tampered'])) {
        Write-Host '  [WARN] 探针无输出(模块未落地或 python 不可用)——不计 drift'
    } elseif ($bf['tampered'] -ne 'False') {
        Write-Host '  [DRIFT] security-hard-coded.md 基线漂移(熔断 F4)——人工底线被改写; 核对后重新登记基线'; $drift++
    } else {
        Write-Host '  [PASS] 硬规则零漂移(tampered=False)'
    }
    if (-not [string]::IsNullOrEmpty($bf['accuracy']) -and $bf['accuracy'] -ne 'None' -and [double]$bf['accuracy'] -lt 0.5) {
        Write-Host '  [WARN] 滚动准确率 <0.50(熔断 F1)——只告警不计 drift; 查 /api/bugfix/accuracy 的 wrong_memories'
    }
} catch {
    Write-Host ('  [WARN] bugfix 探针异常(已吞): ' + $_.Exception.Message)
}
Pop-Location

Write-Host '===== [3/4] 绝对阈值检查(T2.3: 字段缺失=DRIFT 不放行) ====='
foreach ($k in @('api_ext', 'stock_zero')) {
    $v = $ecs[$k]
    if ([string]::IsNullOrEmpty($v)) {
        Write-Host "  [DRIFT] 探测字段 $k 缺失(上游 probe 失败)——不放行, 检查云助手通道"; $drift++
    } elseif ($v -ne '0') {
        Write-Host ("  [DRIFT] {0} = {1}(阈值须为 0)" -f $k, $v); $drift++
    } else {
        Write-Host "  [PASS] $k = 0"
    }
}
if ([string]::IsNullOrEmpty($ecs['api_total'])) {
    Write-Host '  [DRIFT] 探测字段 api_total 缺失——probe 主输出异常'; $drift++
} else {
    Write-Host ("  [PASS] api_total = " + $ecs['api_total'])
}

Write-Host '===== [4/4] 汇总 ====='
$stamp = Get-Date -Format 'yyyy-MM-dd HH:mm:ss'
if ($drift -eq 0) {
    $line = "[$stamp] RESULT: PASS 单端巡检一致"
    Write-Host $line -ForegroundColor Green
} else {
    $line = "[$stamp] RESULT: DRIFT x$drift 详见上方, 对照进化检查清单 A6/C 组处置"
    Write-Host $line -ForegroundColor Red
}
Add-Content (Join-Path $DEP 'patrol-single-last.log') $line -Encoding UTF8
exit $(if ($drift -eq 0) { 0 } else { 2 })

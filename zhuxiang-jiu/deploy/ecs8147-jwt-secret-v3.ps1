﻿﻿﻿# v3: 诊断+重注入一体化——PS 原生 & 调用 nssm(弃 cmd /c 包装, 多变量传参更可靠),
# set 后立即 get 自证, 自证通过才 restart+健康验证
#
# [2026-11-10 修订] 三处按实测证据改写, 勿回退:
#   (1) 第 2 步不再硬编码三元组。`nssm set AppEnvironmentExtra` 是**覆盖式**而非
#       追加, 写死条目清单会抹掉任何未列举的现有变量(五轮坑集之(3): CHAT_LLM_MODE
#       就是这样丢的)。现改为: 先 get 解析现值 → 现存条目全部原样保留 → 缺失的
#       保底项补齐 → JWT_SECRET 换成本轮新值 → 整体回写。
#   (2) 全程不再回显 AppEnvironmentExtra 的**值**。原第 2/3/6 步把 nssm 输出整块
#       打进日志、只用正则掩 JWT_SECRET, 但: `nssm set` 的成功输出本身就含刚写入的
#       明文新密钥(原第 16 行直接泄露); `nssm get` 的输出是 UTF-16 形态(字符间夹
#       NUL), 掩码正则匹配不上(原第 50 行), 活密钥会以 NUL 间隔形态进入云助手留存
#       输出并可还原。现只回键名 + 值长度 + 指纹前 4 位。
#   (3) 解析 nssm get 输出前必须删 \x00(五轮坑集之(5)), 否则 'PYTHONUTF8' 会被拆成
#       'P Y T H O N U T F 8', 分项断言全 False 而误判注入失败。
$ProgressPreference = 'SilentlyContinue'
$ErrorActionPreference = 'Stop'
function Step($msg) { Write-Host "==> $msg" }
function Info($msg) { Write-Host "    $msg" }
# nssm 输出常为 UTF-16 形态(字符间夹 NUL); 统一清洗后再解析
function Clean([object]$o) { return ((([string]$o) -replace "[\x00\r\n\t]", '').Trim()) }

Step '[1/7] 生成新 SECRET(256 位, 服务器端 RNG, 明文不出机)'
$bytes = New-Object byte[] 32
[Security.Cryptography.RNGCryptoServiceProvider]::Create().GetBytes($bytes)
$secret = ([BitConverter]::ToString($bytes)) -replace '-',''
Info ("新 SECRET 长度: " + $secret.Length + "  指纹前4位: " + $secret.Substring(0,4) + "****")

Step '[2/7] 读现值并构造回写条目(现存条目全部保留)'
$rawLines = @(& C:\nginx\nssm.exe get backend8147 AppEnvironmentExtra 2>&1)
$keepName = @()
$keepVal = @()
foreach ($ln in $rawLines) {
    $t = Clean $ln
    if (-not $t) { continue }                  # REG_MULTI_SZ 尾部空行, 直接丢
    if ($t -notmatch '^([^=]+)=(.+)$') {
        # 只报长度不报内容: 畸形条目也可能含敏感值
        throw ('存在无法解析的 AppEnvironmentExtra 条目(' + $t.Length + ' 字符), fail-closed 拒绝注入')
    }
    if ($Matches[1] -eq 'JWT_SECRET') { continue }   # 本轮要替换掉的那一条
    $keepName += $Matches[1]
    $keepVal  += $Matches[2]
}
Info ('现存条目(不含 JWT_SECRET): ' + ($keepName -join ', ') + '  共 ' + $keepName.Count + ' 条')

$want = @{}
$order = @()
for ($i = 0; $i -lt $keepName.Count; $i++) {
    if (-not $want.ContainsKey($keepName[$i])) { $order += $keepName[$i] }
    $want[$keepName[$i]] = $keepVal[$i]       # 同名重复时以最后一条为准
}
# 保底两项必须在位(坑(3) 的直接后果); 现存里没有才补, 已有则尊重现值不覆盖
$pairs = @( @('PYTHONUTF8', '1'), @('CHAT_LLM_MODE', 'shadow') )
foreach ($pair in $pairs) {
    if (-not $want.ContainsKey($pair[0])) {
        $want[$pair[0]] = $pair[1]
        $order += $pair[0]
        Info ('补齐缺失保底项: ' + $pair[0] + '=' + $pair[1])
    }
}
$want['JWT_SECRET'] = $secret
$order += 'JWT_SECRET'
$entries = @()
foreach ($kn in $order) {
    $e = $kn + '=' + $want[$kn]
    # nssm set 以空格分词, 含空白的值会被截断 => 宁可拒绝也不静默写坏
    if ($e -match '\s') { throw ('条目含空白字符, 拒绝注入: ' + $kn) }
    $entries += $e
}
Info ('本轮回写条目数: ' + $entries.Count + '  键名: ' + ($order -join ', '))

Step '[3/7] PS 原生 & 调用 nssm set 整体回写'
# 刻意丢弃 stdout/stderr: nssm set 成功时会把它写入的整串值回显, 其中含明文新密钥
& C:\nginx\nssm.exe set backend8147 AppEnvironmentExtra @entries 2>&1 | Out-Null
$setExit = $LASTEXITCODE
Info ('set ExitCode: ' + $setExit)
if ($setExit -ne 0) { throw 'nssm set 失败(现状保持, 未重启服务)' }

Step '[4/7] 立即 get 自证(逐条比对, 只回键名与布尔结论)'
$postLines = @(& C:\nginx\nssm.exe get backend8147 AppEnvironmentExtra 2>&1)
$post = @{}
foreach ($ln in $postLines) {
    $t = Clean $ln
    if ($t -match '^([^=]+)=(.+)$') { $post[$Matches[1]] = $Matches[2] }
}
Info ('回读键名: ' + (($post.Keys | Sort-Object) -join ', '))
$bad = @()
foreach ($kn in $keepName) {
    if (-not $post.ContainsKey($kn)) { $bad += ($kn + ':丢失') }
    elseif ($post[$kn] -cne $want[$kn]) { $bad += ($kn + ':值变') }
}
$noBad = ($bad.Count -eq 0)
if (-not $noBad) { Info ('保留条目异常: ' + ($bad -join ', ')) }
$jwtOk = ($post.ContainsKey('JWT_SECRET') -and ($post['JWT_SECRET'] -ceq $secret))
$utfOk = ($post.ContainsKey('PYTHONUTF8') -and ($post['PYTHONUTF8'] -ceq $want['PYTHONUTF8']))
$clmOk = ($post.ContainsKey('CHAT_LLM_MODE') -and ($post['CHAT_LLM_MODE'] -ceq $want['CHAT_LLM_MODE']))
Info ("分项: 保留条目无损=$noBad PYTHONUTF8=$utfOk CHAT_LLM_MODE=$clmOk JWT与本轮生成值逐字符一致=$jwtOk")
if (-not ($noBad -and $jwtOk -and $utfOk -and $clmOk)) {
    throw 'set 后 get 自证失败——注入未生效或有条目被抹掉, 不重启服务(现状保持)'
}
Info '自证通过: 现存条目全部保留 + 保底两项在位 + JWT_SECRET 已换成本轮新值'

Step '[5/7] 重启服务(密钥轮换; 已签发 token 全部失效, 会员需重新登录)'
& C:\nginx\nssm.exe restart backend8147 2>&1 | Out-Null
Start-Sleep -Seconds 10
$state = (Get-Service backend8147).Status
Info ("重启后状态: " + $state)
if ($state -ne 'Running') {
    Get-Content C:\backend\logs\service-err.log -Tail 15 -ErrorAction SilentlyContinue | ForEach-Object { Info $_ }
    throw '服务重启失败'
}

Step '[6/7] 健康验证(decision/health 真存活探针; /api/health 匿名 401 系安全层预期)'
$code = curl.exe -s -o NUL -w '%{http_code}' -m 8 http://127.0.0.1:8000/api/decision/health
Info ("本地 decision/health: " + $code)
$code2 = curl.exe -sk -o NUL -w '%{http_code}' -m 10 https://zxjiu.com/api/decision/health
Info ("公网 decision/health: " + $code2)
if ($code -ne '200' -or $code2 -ne '200') { throw '真存活探针未过' }

Step '[7/7] 终态回读(只回键名 + 值长度 + JWT 指纹前4位, 不回任何值)'
$finLines = @(& C:\nginx\nssm.exe get backend8147 AppEnvironmentExtra 2>&1)
foreach ($ln in $finLines) {
    $t = Clean $ln
    if ($t -notmatch '^([^=]+)=(.+)$') { continue }
    $kn = $Matches[1]
    $kv = $Matches[2]
    if ($kn -eq 'JWT_SECRET') {
        Info ('终态 ' + $kn + ': 长度=' + $kv.Length + ' 指纹=' + $kv.Substring(0,4) + '****')
    } else {
        Info ('终态 ' + $kn + ': 长度=' + $kv.Length)
    }
}

Write-Host ''
Write-Host 'V3-DONE: AppEnvironmentExtra 现存条目全保留 + JWT_SECRET 已轮换, 服务健康'

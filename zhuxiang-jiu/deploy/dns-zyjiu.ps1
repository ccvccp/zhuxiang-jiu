﻿﻿﻿﻿﻿﻿﻿﻿﻿﻿﻿﻿﻿﻿﻿﻿﻿﻿﻿﻿﻿﻿﻿﻿﻿﻿﻿﻿﻿﻿﻿﻿﻿﻿﻿﻿﻿﻿﻿# 阿里云云解析 DNS 操作(zyjiu.com 迁移切换专用)
# Mode: query(只读) | switch(切国内 ECS) | rollback(切回海外)
# 签名: RPC POP HMAC-SHA1, 与 oss-put.ps1 同款手工风格
param(
    [ValidateSet('query', 'switch', 'rollback')]
    [string]$Mode = 'query',
    [string]$Domain = 'zyjiu.com',
    [string]$NewValue = '8.147.66.237',   # ECS 国内
    [string]$OldValue = '47.236.61.117'   # 海外
)
$ErrorActionPreference = 'Stop'
$ak = $env:ALIYUN_AK_ID; $sk = $env:ALIYUN_AK_SECRET
if (-not $ak -or -not $sk) { throw 'set $env:ALIYUN_AK_ID / ALIYUN_AK_SECRET first' }

function Get-UtcStamp {
    (Get-Date).ToUniversalTime().ToString('yyyy-MM-ddTHH:mm:ssZ')
}
function Get-Nonce { [guid]::NewGuid().ToString() }

function Encode-Param([string]$s) {
    # POP 规范: URL 编码 + -> %20, * -> %2A, %7E 还原 ~
    $e = [System.Uri]::EscapeDataString($s)
    $e = $e.Replace('+', '%20').Replace('*', '%2A').Replace('%7E', '~')
    $e
}

function Invoke-Alidns([hashtable]$Params) {
    $common = @{
        Format = 'JSON'; Version = '2015-01-09'; AccessKeyId = $ak
        SignatureMethod = 'HMAC-SHA1'; SignatureVersion = '1.0'
        SignatureNonce = Get-Nonce; Timestamp = Get-UtcStamp
    }
    $all = $common + $Params
    $sorted = $all.GetEnumerator() | Sort-Object Name
    $canon = ($sorted | ForEach-Object {
        "$(Encode-Param $_.Name)=$(Encode-Param ([string]$_.Value))"
    }) -join '&'
    $sts = "GET&%2F&$(Encode-Param $canon)"
    $hmac = New-Object System.Security.Cryptography.HMACSHA1
    $hmac.Key = [Text.Encoding]::UTF8.GetBytes($sk + '&')
    $sig = [Convert]::ToBase64String($hmac.ComputeHash([Text.Encoding]::UTF8.GetBytes($sts)))
    $url = "https://alidns.aliyuncs.com/?$canon&Signature=$(Encode-Param $sig)"
    $r = Invoke-RestMethod -Uri $url -Method Get -TimeoutSec 30
    $r
}

Write-Host "==== [$Mode] $Domain ===="
# 1) 查询全部记录
$recs = Invoke-Alidns @{ Action = 'DescribeDomainRecords'; DomainName = $Domain }
if (-not $recs.DomainRecords -or -not $recs.DomainRecords.Record) {
    throw "查询失败或无记录: $($recs | ConvertTo-Json -Depth 3)"
}
Write-Host ("当前记录共 {0} 条:" -f $recs.TotalCount)
$records = $recs.DomainRecords.Record
$records | ForEach-Object {
    Write-Host ("  RR={0,-6} Type={1,-5} Value={2,-16} TTL={3} RecordId={4} Status={5}" -f `
        $_.RR, $_.Type, $_.Value, $_.TTL, $_.RecordId, $_.Status)
}

if ($Mode -eq 'query') { return }

# 2) 切换/回滚: 只改指向旧值/新值服务器的 A 记录(@ 与 www)
$target = if ($Mode -eq 'switch') { $NewValue } else { $OldValue }
$fromVal = if ($Mode -eq 'switch') { $OldValue } else { $NewValue }
foreach ($rr in @('@', 'www')) {
    $rec = $records | Where-Object { $_.RR -eq $rr -and $_.Type -eq 'A' }
    if (-not $rec) { Write-Host "  [SKIP] $rr 无 A 记录"; continue }
    if ($rec.Value -eq $target) {
        Write-Host "  [SKIP] $rr 已指向 $target"; continue
    }
    if ($rec.Value -ne $fromVal) {
        Write-Host ("  [WARN] {0} 当前值 {1} 非预期({2}), 仍执行切换, 请确认" -f $rr, $rec.Value, $fromVal)
    }
    $res = Invoke-Alidns @{
        Action = 'UpdateDomainRecord'; RecordId = $rec.RecordId
        RR = $rr; Type = 'A'; Value = $target; TTL = 300
    }
    Write-Host ("  [OK] {0}: {1} -> {2} (RecordId={3}, TTL=300)" -f $rr, $rec.Value, $target, $rec.RecordId)
}

# 3) 回读验证
Start-Sleep 3
$recs2 = Invoke-Alidns @{ Action = 'DescribeDomainRecords'; DomainName = $Domain }
Write-Host "切换后记录:"
$recs2.DomainRecords.Record | Where-Object { $_.Type -eq 'A' } | ForEach-Object {
    Write-Host ("  RR={0,-6} Value={1} TTL={2}" -f $_.RR, $_.Value, $_.TTL)
}
Write-Host 'DNS-OP-DONE'

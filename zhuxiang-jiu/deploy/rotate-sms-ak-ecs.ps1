# SMS 阿里云 AK 轮换(ECS backend 服务侧) —— 交互式, 必须在 ECS 的 RDP 会话里以【管理员】身份本地运行
# 用法: 先把本脚本拷到 ECS 任意目录(如 C:\release\), 再运行
#   powershell -ExecutionPolicy Bypass -File C:\release\rotate-sms-ak-ecs.ps1
# 【不可走云助手 RunCommand】本脚本含 Read-Host 交互; 且 AK/SK 不得经云助手命令/OSS 中转/任何日志传输
#   (依据 .trae/rules/security-hard-coded.md 一.2 禁止硬编码密钥)
#
# 轮换范围(2026-11-17 排查确认): 本服务只有 services/sms_aliyun.py 消费 RAM AK,
#   键名 SMS_ALIYUN_ACCESS_KEY_ID / SMS_ALIYUN_ACCESS_KEY_SECRET。
#   ASR / 大模型走 DASHSCOPE_API_KEY(百炼 API Key, sk- 形态), 与本次 RAM AK 无关, 不动;
#   SMS_ALIYUN_SIGN_NAME / SMS_ALIYUN_TEMPLATE_CODE / SMS_ALIYUN_MARGIN_TEMPLATE_CODE 亦不动。
#
# 流程: 备份 .env → 幂等替换两个键 → 重启 backend8147 → 用【新 AK】直调 STS GetCallerIdentity 验证
#   鉴权失败(4xx) → 自动还原 .env 并重启, 恢复旧 Key
#   网络不可达     → 不回滚, 只告警(避免因网络问题误撤有效 Key)
# 幂等: 已存在的键就地替换, 不产生重复键; 覆盖前先备份(依据 二.4 备份先于写入)
param(
    [string]$EnvFile = 'C:\backend\.env',
    [string]$ServiceName = 'backend8147',
    [int]$Port = 8000,
    [switch]$NoRestart
)
$ErrorActionPreference = 'Continue'

$EnvAkId = 'SMS_ALIYUN_ACCESS_KEY_ID'
$EnvAkSk = 'SMS_ALIYUN_ACCESS_KEY_SECRET'

function Fail([string]$msg) {
    Write-Host ('  [FAIL] ' + $msg)
    Write-Host 'SMS-AK-ROTATE-FAILED'
    exit 1
}
function Mask([string]$s) {
    if ([string]::IsNullOrEmpty($s)) { return '<empty>' }
    if ($s.Length -le 8) { return '****' }
    return $s.Substring(0, 8) + '****'
}
function Percent-Encode([string]$s) {
    $e = [Uri]::EscapeDataString([string]$s)
    return $e.Replace('+', '%20').Replace('*', '%2A').Replace('%7E', '~')
}
function Get-EnvRaw([string]$path) {
    $t = [Text.Encoding]::UTF8.GetString([IO.File]::ReadAllBytes($path))
    if ($t.Length -gt 0 -and $t[0] -eq [char]0xFEFF) { return $t.Substring(1) }
    return $t
}
function Get-EnvLines([string]$text, [string]$key) {
    $pat = '(?m)^[ \t]*' + $key + '[ \t]*=.*$'
    return @([regex]::Matches($text, $pat) | ForEach-Object { $_.Value })
}
function Invoke-StsGetCallerIdentity([string]$AkId, [string]$AkSecret) {
    $p = [ordered]@{
        'Action'           = 'GetCallerIdentity'
        'Version'          = '2015-04-01'
        'Format'           = 'JSON'
        'AccessKeyId'      = $AkId
        'SignatureMethod'  = 'HMAC-SHA1'
        'SignatureVersion' = '1.0'
        'SignatureNonce'   = [guid]::NewGuid().ToString('N')
        'Timestamp'        = [DateTime]::UtcNow.ToString('yyyy-MM-ddTHH:mm:ssZ')
    }
    $canon = ''
    foreach ($k in ($p.Keys | Sort-Object)) {
        if ($canon.Length -gt 0) { $canon += '&' }
        $canon += (Percent-Encode $k) + '=' + (Percent-Encode $p[$k])
    }
    $sts = 'GET&' + (Percent-Encode '/') + '&' + (Percent-Encode $canon)
    $hmac = New-Object System.Security.Cryptography.HMACSHA1
    try {
        $hmac.Key = [Text.Encoding]::UTF8.GetBytes($AkSecret + '&')
        $sig = [Convert]::ToBase64String($hmac.ComputeHash([Text.Encoding]::UTF8.GetBytes($sts)))
    } finally { $hmac.Dispose() }
    $url = 'https://sts.aliyuncs.com/?' + $canon + '&Signature=' + (Percent-Encode $sig)
    try {
        $resp = Invoke-WebRequest -Uri $url -UseBasicParsing -TimeoutSec 20 -ErrorAction Stop
        return @{ http = [int]$resp.StatusCode; body = $resp.Content }
    } catch [System.Net.WebException] {
        $r = $_.Exception.Response
        if ($null -ne $r) {
            try {
                $sr = New-Object System.IO.StreamReader($r.GetResponseStream())
                $b = $sr.ReadToEnd()
                $sr.Dispose()
                return @{ http = [int]$r.StatusCode; body = $b }
            } catch { }
        }
        return @{ http = 0; body = $_.Exception.Message }
    } catch {
        return @{ http = 0; body = $_.Exception.Message }
    }
}

Write-Host '== 0. 前置检查 =='
$isAdmin = ([Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
Write-Host ('  管理员会话: ' + $isAdmin)
if (-not $isAdmin) { Fail '需以管理员身份运行(写 C:\backend\.env + 重启服务); fail-closed 退出, 未写入任何内容' }
Write-Host ('  PowerShell: ' + $PSVersionTable.PSVersion.ToString())
Write-Host ('  目标 env 文件: ' + $EnvFile + '   存在: ' + (Test-Path $EnvFile))
if (-not (Test-Path $EnvFile)) { Fail '目标 .env 不存在; 请核对 backend 代码根(实测为 C:\backend), fail-closed 退出' }

$svc = Get-CimInstance Win32_Service -Filter ("Name='" + $ServiceName + "'") -EA SilentlyContinue
if (-not $svc) { Fail ('服务 ' + $ServiceName + ' 不存在; fail-closed 退出') }
Write-Host ('  服务 ' + $ServiceName + ' 状态: ' + $svc.State + '   启动模式: ' + $svc.StartMode)

# 确认 --env-file 确实指向本文件, 防止改错文件。
# nssm 形态陷阱: Win32_Service.ProcessId 指向 nssm.exe 本身, 它的命令行【不含】uvicorn 参数;
# 真正的启动参数在 nssm 注册表 Parameters\AppParameters 与其派生的 python 子进程里 ⇒ 两处都查。
# 只回显"证据来源 + pid", 不打印完整命令行(依据 一.10 与 二.1)。
$envFileLc = $EnvFile.ToLower()
$evidence = @()
$nssmArgs = (Get-ItemProperty -Path ('HKLM:\SYSTEM\CurrentControlSet\Services\' + $ServiceName + '\Parameters') -Name AppParameters -EA SilentlyContinue).AppParameters
if ($nssmArgs -and $nssmArgs.ToLower().Contains($envFileLc)) { $evidence += 'nssm:AppParameters' }
$procHits = @(Get-CimInstance Win32_Process -EA SilentlyContinue | Where-Object {
        $_.ProcessId -ne $PID -and $_.CommandLine -and $_.CommandLine.ToLower().Contains($envFileLc) })
if ($procHits.Count -gt 0) { $evidence += ('process:' + (($procHits | ForEach-Object { $_.ProcessId }) -join ',')) }
Write-Host ('  --env-file 指向本文件的证据: ' + $(if ($evidence.Count -gt 0) { $evidence -join ' | ' } else { 'NONE' }))
if ($evidence.Count -eq 0) { Fail '未发现任何配置或进程引用该 .env; 改它不会生效, fail-closed 退出, 未写入任何内容' }
Remove-Variable svc, nssmArgs, procHits, envFileLc, evidence -Force -EA SilentlyContinue

Write-Host '== 1. 当前 AK(只读, 掩码) =='
$raw = Get-EnvRaw $EnvFile
$curIdLines = Get-EnvLines $raw $EnvAkId
$curSkLines = Get-EnvLines $raw $EnvAkSk
if ($curIdLines.Count -ne 1) { Fail ($EnvAkId + ' 命中 ' + $curIdLines.Count + ' 行(应为 1); 重复键会让 dotenv 取值歧义, 请先人工清理') }
if ($curSkLines.Count -ne 1) { Fail ($EnvAkSk + ' 命中 ' + $curSkLines.Count + ' 行(应为 1); 同上') }
$curId = ($curIdLines[0] -replace '^[^=]*=', '').TrimEnd("`r")
$curSk = ($curSkLines[0] -replace '^[^=]*=', '').TrimEnd("`r")
Write-Host ('  ' + $EnvAkId + ' = ' + (Mask $curId) + '   长度: ' + $curId.Length)
Write-Host ('  ' + $EnvAkSk + ' 长度: ' + $curSk.Length + '   (不回显任何字符)')
Remove-Variable curSkLines, curSk -Force -EA SilentlyContinue

Write-Host '== 2. 采集新 AK(交互输入, 不落 shell 历史) =='
$newId = (Read-Host '  新 AccessKey ID (LTAI 开头 24 位; 可与 CSV 逐字核对)').Trim()
if ($newId -notmatch '^LTAI[A-Za-z0-9]{20}$') { Fail ('AccessKey ID 形态非法(须 LTAI + 20 位字母数字): ' + (Mask $newId)) }
if ($newId -eq $curId) { Fail '新 ID 与 .env 中现有 ID 相同, 无需轮换; 退出, 未写入任何内容' }

$s1 = Read-Host '  新 AccessKey Secret (输入不回显)' -AsSecureString
$s2 = Read-Host '  再输一次确认' -AsSecureString
$b1 = [Runtime.InteropServices.Marshal]::SecureStringToBSTR($s1)
$b2 = [Runtime.InteropServices.Marshal]::SecureStringToBSTR($s2)
try {
    $newSk = [Runtime.InteropServices.Marshal]::PtrToStringAuto($b1)
    $newSk2 = [Runtime.InteropServices.Marshal]::PtrToStringAuto($b2)
} finally {
    [Runtime.InteropServices.Marshal]::ZeroFreeBSTR($b1)
    [Runtime.InteropServices.Marshal]::ZeroFreeBSTR($b2)
    Remove-Variable s1, s2 -Force -EA SilentlyContinue
}
if ($newSk -ne $newSk2) {
    Remove-Variable newSk, newSk2 -Force -EA SilentlyContinue
    Fail '两次 Secret 不一致; fail-closed 退出, 未写入任何内容'
}
Remove-Variable newSk2 -Force -EA SilentlyContinue
if ($newSk -notmatch '^[A-Za-z0-9]{30}$') {
    $badLen = $newSk.Length
    Remove-Variable newSk -Force -EA SilentlyContinue
    Fail ('Secret 形态非法(须 30 位字母数字, 实测输入长度 ' + $badLen + '); fail-closed 退出, 未写入任何内容')
}
$skLen = $newSk.Length
Write-Host ('  新 ID: ' + (Mask $newId) + '   新 Secret 长度: ' + $skLen)
Write-Host ('  旧 ID: ' + (Mask $curId) + '   (轮换验证通过后再去控制台禁用)')
Remove-Variable curIdLines, curId, raw -Force -EA SilentlyContinue

Write-Host '== 3. 备份 .env(依据 二.4 备份先于写入) =='
$bak = $EnvFile + '.bak-ak.' + (Get-Date -Format 'yyyyMMddHHmmss')
Copy-Item $EnvFile $bak -Force
Write-Host ('  已备份: ' + $bak + '   字节数: ' + (Get-Item $bak).Length)

Write-Host '== 4. 写入两键(就地替换, 行尾统一 LF) =='
$raw = Get-EnvRaw $EnvFile
# 值行刻意用 LF 收尾: 若值尾残留 \r 会被当成 AK/SK 的一部分(dotenv 各版本对 \r 处理不一致),
# 表现为 InvalidAccessKeyId 或 SignatureDoesNotMatch, 且极难排查。既有行的 CRLF 原样保留。
$pair = [ordered]@{}
$pair[$EnvAkId] = $newId
$pair[$EnvAkSk] = $newSk
foreach ($k in $pair.Keys) {
    # Regex.Replace 的替换串里 $ 是特殊字符($1/$&), 故转义为 $$; 字符集已禁 $, 此处为纵深防御
    $v = ([string]$pair[$k]).Replace('$', '$$')
    $pat = '(?m)^[ \t]*' + $k + '[ \t]*=.*$'
    if ([regex]::IsMatch($raw, $pat)) {
        $raw = [regex]::Replace($raw, $pat, ($k + '=' + $v))
        Write-Host ('  就地替换: ' + $k)
    } else {
        if ($raw.Length -gt 0 -and -not $raw.EndsWith("`n")) { $raw += "`n" }
        $raw += $k + '=' + $v + "`n"
        Write-Host ('  追加新键: ' + $k)
    }
}
[IO.File]::WriteAllText($EnvFile, $raw, (New-Object Text.UTF8Encoding $false))
Remove-Variable raw, pair, k, v -Force -EA SilentlyContinue
Write-Host ('  已写回: ' + $EnvFile + '   字节数: ' + (Get-Item $EnvFile).Length)

Write-Host '== 5. 重启服务使 env 生效(env 只在启动时读一次) =='
if ($NoRestart) {
    Write-Host ('  -NoRestart: 已跳过。env 未生效, 需手工执行 Restart-Service ' + $ServiceName + ' -Force')
} else {
    Write-Host ('  重启 ' + $ServiceName + ' 会中断在途请求(数秒)')
    $ans = (Read-Host '  现在重启? (y/N)').Trim().ToLower()
    if ($ans -ne 'y') {
        Write-Host ('  已跳过重启。env 未生效, 需手工执行 Restart-Service ' + $ServiceName + ' -Force')
    } else {
        try {
            Restart-Service $ServiceName -Force -EA Stop
        } catch {
            Write-Host ('  [WARN] 重启报错: ' + $_.Exception.Message)
        }
        $okListen = $false
        for ($i = 1; $i -le 20; $i++) {
            Start-Sleep -Seconds 1
            $ln = @(Get-NetTCPConnection -LocalPort $Port -State Listen -EA SilentlyContinue)
            if ($ln.Count -gt 0) { $okListen = $true; Write-Host ('  端口 ' + $Port + ' 已监听 pid=' + $ln[0].OwningProcess + ' (第 ' + $i + ' 秒)'); break }
        }
        Write-Host ('  服务状态: ' + (Get-Service $ServiceName).Status)
        if (-not $okListen) { Write-Host ('  [WARN] ' + $Port + ' 秒内未监听端口 ' + $Port + '; 继续做 AK 验证, 但请随后查看服务日志') }
        Remove-Variable ln -Force -EA SilentlyContinue
    }
}

Write-Host '== 6. 自检(只回显计数/长度/布尔, 绝不回显值) =='
$chk = Get-EnvRaw $EnvFile
foreach ($k in @($EnvAkId, $EnvAkSk)) {
    $hit = Get-EnvLines $chk $k
    $hasCR = ($hit.Count -gt 0 -and $hit[0].EndsWith("`r"))
    $val = if ($hit.Count -gt 0) { ($hit[0] -replace '^[^=]*=', '') } else { '' }
    $extra = ''
    if ($k -eq $EnvAkId) { $extra = '   与新输入一致: ' + ($val -eq $newId) }
    else { $extra = '   与新输入一致: ' + ($val -eq $newSk) }
    Write-Host ('  ' + $k + '  行数(应为1)=' + $hit.Count + '  值非空=' + [bool]$val + '  值含CR(必须False)=' + $hasCR + $extra)
    if ($hit.Count -ne 1) { Fail ($k + ' 命中 ' + $hit.Count + ' 行(应为 1); 可用步骤 3 的备份回滚') }
    if ($hasCR) { Fail ($k + ' 值尾残留 CR, AK/SK 会被解析成带 \r 的字符串; 可用步骤 3 的备份回滚') }
    if ($k -eq $EnvAkId) {
        if ($val -ne $newId) { Fail ($k + ' 与新输入不一致; 可用步骤 3 的备份回滚') }
    } else {
        if ($val -ne $newSk) { Fail ($k + ' 与新输入不一致; 可用步骤 3 的备份回滚') }
    }
    Remove-Variable val -Force -EA SilentlyContinue
}
Remove-Variable chk, hit, hasCR -Force -EA SilentlyContinue

Write-Host '== 7. 用新 AK 直调 STS GetCallerIdentity(唯一能证明新 Key 有效的判据) =='
$probe = $null
try {
    [Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12
    $probe = Invoke-StsGetCallerIdentity $newId $newSk
} catch {
    $probe = @{ http = 0; body = $_.Exception.Message }
}
Write-Host ('  HTTP: ' + $probe.http)
$identity = $null
try { $identity = $probe.body | ConvertFrom-Json } catch { }
if ($probe.http -eq 200 -and $identity -and $identity.Arn) {
    Write-Host ('  身份: ' + $identity.Arn)
    Write-Host ('  AccountId: ' + $identity.AccountId + '   RequestId: ' + $identity.RequestId)
    Write-Host '  新 Key 有效 ✓'
} elseif ($probe.http -eq 0) {
    Write-Host '  [WARN] STS 网络不可达, 无法验证(不代表 Key 无效)。.env 已写入且服务已重启, 未回滚。'
    Write-Host ('  详情: ' + $probe.body)
    Write-Host '  处置: 网络恢复后重跑本脚本(会识别 ID 相同并退出) 或用另一台机器验证; 确认无效再回滚。'
} else {
    $code = if ($identity) { $identity.Code } else { '' }
    $msgTxt = if ($identity) { $identity.Message } else { $probe.body }
    Write-Host ('  [FAIL] 新 Key 鉴权失败: ' + $code + ' / ' + $msgTxt)
    Write-Host '  正在回滚 .env 并重启服务, 恢复旧 Key ...'
    Copy-Item $bak $EnvFile -Force
    try { Restart-Service $ServiceName -Force -EA Stop } catch { Write-Host ('  [WARN] 回滚后重启报错: ' + $_.Exception.Message) }
    Start-Sleep -Seconds 5
    Write-Host ('  回滚后服务状态: ' + (Get-Service $ServiceName).Status)
    Fail '新 AK 鉴权未通过, 已回滚到旧 Key; 请核对控制台上该 Key 是否存在/启用、是否属于同一 RAM 用户、Secret 是否抄错'
}
Remove-Variable newSk, newId, probe, identity -Force -EA SilentlyContinue

Write-Host '== 8. 回滚与后续 =='
Write-Host ('  回滚: Copy-Item ' + $bak + ' ' + $EnvFile + ' -Force ; Restart-Service ' + $ServiceName + ' -Force')
Write-Host '  后续: 1) 在 ECS 上触发一次真实短信(登录验证码)确认业务通;'
Write-Host '        2) 观察 7 天无异常后, 到 RAM 控制台禁用旧 Key, 再择期删除;'
Write-Host '        3) 删除本机下载的明文 CSV, 或转存密码管理器。'
Write-Host 'SMS-AK-ROTATE-DONE'

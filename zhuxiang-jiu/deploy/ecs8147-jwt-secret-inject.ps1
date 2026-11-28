# 挂账处置: backend8147 生产 JWT_SECRET 注入(服务器端生成, 不经传输通道)
# 背景: 竹演 T1.4 硬否决发现——auth.py DEFAULT_JWT_SECRET dev 字面量, 生产 nssm
#       环境仅有 PYTHONUTF8=1, JWT_SECRET 未注入=生产实际使用 dev 默认密钥。
# 方案: 服务器端 RNG 生成 256 位 SECRET → nssm AppEnvironmentExtra 注入
#       (动态保留现有非 JWT_SECRET 条目) → 重启服务 → 健康+注入双验证
#       (只回键名/长度/指纹前4位, 全程不回显任何环境变量的值)。
# 影响: 密钥轮换后已签发 token 全部失效(会员需重新登录)——安全修复必然代价。
#
# [2026-11-10 修订] 两条实测结论写死在此, 勿再凭注释推断:
#   1) 真源唯一 = nssm 注册表 Parameters\AppEnvironmentExtra(REG_MULTI_SZ)。
#      `nssm set` 是**覆盖式**而非追加, 故第 3 步必须先解析现存条目再整体回写;
#      硬编码条目清单会抹掉未列举的现有变量(原版写死 PYTHONUTF8+JWT_SECRET,
#      会抹掉 CHAT_LLM_MODE=shadow)。
#   2) **生产 .env 里不得写 JWT_SECRET**。加载器是 uvicorn `--env-file` →
#      `dotenv.load_dotenv(dotenv_path=..., override=False)`, 不覆盖已存在的
#      进程环境 ⇒ nssm 已注入时 .env 里那行是永不生效的死键(活体探针实证:
#      用 .env 那把签发的 token 被服务端判「签名不匹配」, 用 nssm 那把则通过
#      签名校验进入下游)。core/auth.py:112 是裸 os.environ.get, 不解析文件;
#      唯一例外是 scripts/voice_health_agent.py:70-77——它由计划任务拉起,
#      拿不到 AppEnvironmentExtra, 只能自己读 nssm 注册表。
#      ⇒ main.py:561 报错文案里「生产必须在 /opt/zhuxiang/.env 配置」的说法
#        对本生产机(Windows + nssm 托管)不成立, 以本文件为准。
$ProgressPreference = 'SilentlyContinue'
$ErrorActionPreference = 'Stop'
function Step($msg) { Write-Host "==> $msg" }
function Info($msg) { Write-Host "    $msg" }

Step '[1/6] 预检: 服务与当前环境'
$svc = Get-Service backend8147 -ErrorAction Stop
Info ("服务状态: " + $svc.Status)
$curEnv = cmd /c "C:\nginx\nssm.exe get backend8147 AppEnvironmentExtra" 2>&1
# 只回键名: AppEnvironmentExtra 含活密钥, 经云助手执行时整块回显=明文进留存输出
$curKeys = @()
foreach ($ln in $curEnv) {
    $t = ([string]$ln).Trim()
    if ($t -match '^([^=]+)=') { $curKeys += $Matches[1] }
}
Info ("当前 AppEnvironmentExtra 键名: " + ($curKeys -join ', '))
$health0 = curl.exe -s -o NUL -w '%{http_code}' -m 5 http://127.0.0.1:8000/api/health
Info ("注入前 /api/health: " + $health0)

Step '[2/6] 服务器端生成 256 位随机 SECRET(不回传明文)'
$bytes = New-Object byte[] 32
[Security.Cryptography.RNGCryptoServiceProvider]::Create().GetBytes($bytes)
$secret = ([BitConverter]::ToString($bytes)) -replace '-',''
Info ("SECRET 长度: " + $secret.Length + "  指纹前4位: " + $secret.Substring(0,4) + "****")

Step '[3/6] nssm 注入环境变量(动态保留现有非 JWT_SECRET 条目)'
# nssm set 覆盖式: 从第 1 步读到的 $curEnv 里挑出全部非 JWT_SECRET 条目原样保留
$keep = @()
foreach ($ln in $curEnv) {
    $t = ([string]$ln).Trim()
    if (-not $t) { continue }                              # 尾部空行(malformed)直接丢
    if ($t -notmatch '^[^=]+=.+$') { throw '存在无法解析的 AppEnvironmentExtra 条目, fail-closed 拒绝注入' }
    if ($t.Split('=')[0] -eq 'JWT_SECRET') { continue }
    $keep += $t
}
$entries = $keep + ('JWT_SECRET=' + $secret)
foreach ($e in $entries) {
    # nssm set 以空格分词, 含空白的值会被截断 ⇒ 宁可拒绝也不静默写坏
    if ($e -match '\s') { throw ('条目含空白字符, 拒绝注入: ' + $e.Split('=')[0]) }
}
Info ('保留条目: ' + (($keep | ForEach-Object { $_.Split('=')[0] }) -join ', '))
cmd /c ("C:\nginx\nssm.exe set backend8147 AppEnvironmentExtra " + ($entries -join ' '))
if ($LASTEXITCODE -ne 0) { throw 'nssm set 失败' }
Info '已写入 AppEnvironmentExtra'

Step '[4/6] 重启服务(密钥轮换)'
cmd /c "C:\nginx\nssm.exe restart backend8147"
Start-Sleep -Seconds 10
$state = (Get-Service backend8147).Status
Info ("重启后状态: " + $state)
if ($state -ne 'Running') {
    Info '!! 服务未起, stderr 尾部:'
    Get-Content C:\backend\logs\service-err.log -Tail 15 -ErrorAction SilentlyContinue | ForEach-Object { Info $_ }
    throw '服务重启失败'
}

Step '[5/6] 健康验证(本地+公网)'
$code = curl.exe -s -o NUL -w '%{http_code}' -m 8 http://127.0.0.1:8000/api/health
Info ("本地 /api/health: " + $code)
$code2 = curl.exe -sk -o NUL -w '%{http_code}' -m 10 https://zxjiu.com/api/health
Info ("公网 /api/health: " + $code2)
if ($code -ne '200' -or $code2 -ne '200') { throw '健康检查未过' }

Step '[6/6] 注入核验(nssm 回读配置, 只回键名与指纹前4位)'
$dump = @(cmd /c "C:\nginx\nssm.exe get backend8147 AppEnvironmentExtra" 2>&1)
$dumpKeys = @()
$jwtLine = ''
foreach ($ln in $dump) {
    $t = ([string]$ln).Trim()
    if ($t -match '^([^=]+)=') { $dumpKeys += $Matches[1] }
    if ($t -match '^JWT_SECRET=(.+)$' -and -not $jwtLine) { $jwtLine = $t }
}
Info ("回读键名: " + ($dumpKeys -join ', '))
if (-not $jwtLine) { throw 'nssm 回读未见 JWT_SECRET' }
if ($jwtLine -notmatch '^JWT_SECRET=([0-9A-F]{64})$') { throw 'JWT_SECRET 值形态异常(应为 64 位大写 hex)' }
$fp4 = $Matches[1].Substring(0, 4)
Info ("nssm 回读指纹: " + $fp4 + "**** (与生成指纹一致即注入成功)")
if ($fp4 -ne $secret.Substring(0, 4)) { throw '指纹不一致' }

Write-Host ''
Write-Host 'INJECT-DONE: JWT_SECRET 已生产注入(256位服务器端生成), 服务健康, 密钥已轮换'

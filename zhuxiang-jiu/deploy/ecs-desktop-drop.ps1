# ecs-desktop-drop.ps1 -- drop any installer/setup onto the ECS PUBLIC desktop.
# Consolidates the proven 2026-11-08 DiskTool flow into one reusable tool:
#   local fingerprint precheck -> OSS V1 PUT (+anon HEAD + roundtrip hash)
#   -> cloud assistant download to C:\Users\Public\Desktop + sha256 verify + unblock
#   -> poll real InvokeId result -> delete OSS transit copy (unless -KeepOss).
#
# Usage:
#   powershell -NoProfile -ExecutionPolicy Bypass -File deploy\ecs-desktop-drop.ps1 -SrcFile D:\path\setup.exe
#   ... -SrcFile D:\x.exe -KeepOss                    # keep the OSS copy
#   ... -SrcFile D:\x.exe -RegionId cn-wulanchabu -InstanceId i-0jl2lh29xbe4d0sownat   # old box
#
# Reuses deploy\aliyun-ecs-rpc.ps1 (Send/Invoke, real InvokeId, no fabrication).
# Credentials: $env:ALIYUN_AK_ID / ALIYUN_AK_SECRET (never printed, never hardcoded).
# Remote script is generated ASCII-only; non-ASCII filenames travel as base64 UTF-8
# (PS5 no-BOM/ANSI misread trap). Machine defaults target the 2025 box
# (cn-beijing / i-2zebz5dnx9903xdsbi7m / Windows Server 2025 Datacenter).
param(
    [Parameter(Mandatory = $true)][string]$SrcFile,
    [string]$RegionId   = 'cn-beijing',
    [string]$InstanceId = 'i-2zebz5dnx9903xdsbi7m',
    [string]$Bucket     = 'zxjiu-videos',
    [string]$Endpoint   = 'oss-cn-hangzhou.aliyuncs.com',
    [string]$KeyPrefix  = 'deploy/ecs8147',
    [switch]$KeepOss,
    [int]$PollTimeoutSec = 300
)
$ErrorActionPreference = 'Stop'
$rpc = Join-Path $PSScriptRoot 'aliyun-ecs-rpc.ps1'

# ---------- 0. prechecks ----------
$ak = $env:ALIYUN_AK_ID; $sk = $env:ALIYUN_AK_SECRET
if (-not $ak -or -not $sk) { throw 'set $env:ALIYUN_AK_ID / ALIYUN_AK_SECRET first' }
if (-not (Test-Path -LiteralPath $rpc)) { throw "helper not found: $rpc" }
$f = Get-Item -LiteralPath $SrcFile
if (-not $f) { throw "src not found: $SrcFile" }
if ($f.Length -eq 0) { throw 'refusing to ship an empty file' }
$sha  = (Get-FileHash -LiteralPath $f.FullName -Algorithm SHA256).Hash.ToLower()
$len  = $f.Length
$name = $f.Name
$key  = "$KeyPrefix/$name"
$url  = "https://$Bucket.$Endpoint/$([Uri]::EscapeDataString($key))"
Write-Host ("src      : " + $f.FullName)
Write-Host ("size/sha : $len bytes / " + $sha.Substring(0,12) + "...")
Write-Host ("oss key  : $key")

# ---------- 1. OSS V1 PUT ----------
function Get-OssSig([string]$verb, [string]$contentType, [string]$date, [string]$resource) {
    $sts = "$verb`n`n$contentType`n$date`n$resource"
    $hmac = New-Object System.Security.Cryptography.HMACSHA1
    $hmac.Key = [Text.Encoding]::UTF8.GetBytes($sk)
    return [Convert]::ToBase64String($hmac.ComputeHash([Text.Encoding]::UTF8.GetBytes($sts)))
}
$date = (Get-Date).ToUniversalTime().ToString('R')
$sig  = Get-OssSig 'PUT' 'application/octet-stream' $date "/$Bucket/$key"
$null = Invoke-WebRequest -Uri $url -Method Put -InFile $f.FullName -ContentType 'application/octet-stream' `
    -Headers @{ 'Date' = $date; 'Authorization' = "OSS $ak`:$sig" } -UseBasicParsing -TimeoutSec 900
$head = Invoke-WebRequest -Uri $url -Method Head -UseBasicParsing -TimeoutSec 30
if ([string]$head.Headers['Content-Length'] -ne $len) { throw "HEAD size mismatch: $($head.Headers['Content-Length'])" }
$tmpChk = Join-Path $env:TEMP ("drop-chk-" + [Guid]::NewGuid().ToString('N'))
Invoke-WebRequest -Uri $url -OutFile $tmpChk -UseBasicParsing -TimeoutSec 300
$dlSha = (Get-FileHash -LiteralPath $tmpChk -Algorithm SHA256).Hash.ToLower()
Remove-Item -LiteralPath $tmpChk -Force
if ($dlSha -ne $sha) { throw "OSS roundtrip sha mismatch: $dlSha" }
Write-Host "oss      : PUT + HEAD + roundtrip-hash OK (anonymous readable)"

# ---------- 2. generate ASCII-only remote script (filename travels base64) ----------
$nameB64 = [Convert]::ToBase64String([Text.Encoding]::UTF8.GetBytes($name))
$inner = @"
`$ErrorActionPreference = 'Stop'
`$name = [Text.Encoding]::UTF8.GetString([Convert]::FromBase64String('$nameB64'))
`$url = '$url'
`$dst = Join-Path 'C:\Users\Public\Desktop' `$name
`$expectSha = '$sha'; `$expectLen = $len
if (Test-Path -LiteralPath `$dst) {
    `$old = (Get-FileHash -LiteralPath `$dst -Algorithm SHA256).Hash.ToLower()
    Write-Host ("NOTE: target exists, old sha=" + `$old.Substring(0,12) + " (overwriting)")
}
[Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12
Invoke-WebRequest -Uri `$url -OutFile `$dst -UseBasicParsing -TimeoutSec 600
`$h = (Get-FileHash -LiteralPath `$dst -Algorithm SHA256).Hash.ToLower()
`$n = (Get-Item -LiteralPath `$dst).Length
if (`$h -eq `$expectSha -and `$n -eq `$expectLen) {
    Unblock-File -Path `$dst
    Write-Host ("PUBLIC-DESKTOP-OK bytes=`$n sha=" + `$h.Substring(0,12) + " path=`$dst")
} else {
    Write-Host "HASH-FAILED got=`$h bytes=`$n"; exit 2
}
"@
$innerPath = Join-Path $env:TEMP ("drop-inner-" + [Guid]::NewGuid().ToString('N') + '.ps1')
[IO.File]::WriteAllText($innerPath, $inner, (New-Object Text.UTF8Encoding($false)))

# ---------- 3. send via cloud assistant (child-process capture: real InvokeId) ----------
$sendOut = powershell -NoProfile -ExecutionPolicy Bypass -File $rpc Send `
    -RegionId $RegionId -InstanceId $InstanceId -CommandFile $innerPath -CommandName desktop-drop
if ("$sendOut" -match 'InvokeId:\s*(t-\S+)') { $iid = $Matches[1] } else {
    Remove-Item -LiteralPath $innerPath -Force -ErrorAction SilentlyContinue
    throw "no InvokeId captured: $($sendOut -join ' ')"
}
Write-Host "sent     : InvokeId=$iid"

# ---------- 4. poll until finished ----------
$deadline = (Get-Date).AddSeconds($PollTimeoutSec)
$result = ''
while ((Get-Date) -lt $deadline) {
    Start-Sleep -Seconds 10
    $invOut = (powershell -NoProfile -ExecutionPolicy Bypass -File $rpc Invoke -RegionId $RegionId -InvokeId $iid) -join "`n"
    if ($invOut -match 'ExitCode:') { $result = $invOut; break }
    Write-Host '  ...running'
}
Remove-Item -LiteralPath $innerPath -Force -ErrorAction SilentlyContinue
if (-not $result) { throw "poll timeout after ${PollTimeoutSec}s (InvokeId=$iid); check manually with: powershell -File $rpc Invoke -RegionId $RegionId -InvokeId $iid" }
Write-Host $result

$ok = ($result -match 'ExitCode:\s*0' -and $result -match 'PUBLIC-DESKTOP-OK')

# ---------- 5. delete OSS transit copy unless -KeepOss ----------
if (-not $KeepOss) {
    $date2 = (Get-Date).ToUniversalTime().ToString('R')
    $sig2  = Get-OssSig 'DELETE' '' $date2 "/$Bucket/$key"
    $null = Invoke-WebRequest -Uri $url -Method Delete `
        -Headers @{ 'Date' = $date2; 'Authorization' = "OSS $ak`:$sig2" } -UseBasicParsing -TimeoutSec 60
    try {
        $null = Invoke-WebRequest -Uri $url -Method Head -UseBasicParsing -TimeoutSec 30
        Write-Host 'WARN: OSS copy still present after DELETE'
    } catch { Write-Host 'oss      : transit copy deleted (HEAD 404 verified)' }
} else {
    Write-Host "oss      : kept (-KeepOss): $url"
}

if ($ok) {
    Write-Host ''
    Write-Host 'DESKTOP-DROP-DONE  (installer is on the PUBLIC desktop, verified, unblocked)'
    Write-Host 'next    : RDP in and double-click to install; afterwards a shortcut to'
    Write-Host '          C:\Users\Public\Desktop can be created the same way (see deploy\tmp\disktool-desktop-lnk-ecs.ps1).'
} else {
    Write-Host 'DESKTOP-DROP-FAILED (see invocation output above)'
    exit 2
}

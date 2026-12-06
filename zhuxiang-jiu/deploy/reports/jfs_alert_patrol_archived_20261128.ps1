# jfs_alert_patrol.ps1 -- ECS-A metadata Redis reachability patrol (JFS)
# Runs every 5 minutes as task \JfsAlert (SYSTEM). Pure ASCII. PS 5.1.
# Emits mail ONLY on state transitions (DOWN / RECOVERED), never on steady state.
# Exit code is always 0 so the scheduler never marks the task failed.
#
# Why the probe speaks the Redis protocol instead of a bare TCP connect:
# port 6380 on this host is an stunnel listener (the owning pid is stunnel.exe), so a
# plain TCP connect still succeeds while the redis backend behind it is dead.
# PING over the tunnel is the only signal that tracks real usability. A reply of
# '-NOAUTH Authentication required.' is still a reply: the backend answered.
param()

$ErrorActionPreference = 'Stop'

$AlarmDir    = 'C:\ProgramData\jfsalert'
$StateFile   = Join-Path $AlarmDir 'state.txt'
$PendingFile = Join-Path $AlarmDir 'pending.txt'
$LogFile     = Join-Path $AlarmDir 'alert.log'
$LogMax      = 262144
$CredFile    = 'C:\jfs-secrets\smtp-code.txt'
$MailFrom    = '728696919@qq.com'
$MailTo      = '728696919@qq.com'
$SmtpHost    = 'smtp.qq.com'
$SmtpPort    = 587
$TargetHost  = '127.0.0.1'
$TargetPort  = 6380
$HostTag     = 'ECS-A'

function Write-Log([string]$line) {
  try {
    if ((Test-Path -LiteralPath $LogFile) -and ((Get-Item -LiteralPath $LogFile).Length -gt $LogMax)) {
      Move-Item -LiteralPath $LogFile -Destination ($LogFile + '.1') -Force
    }
    $ts = (Get-Date).ToString('yyyy-MM-dd HH:mm:ss')
    Add-Content -LiteralPath $LogFile -Value ($ts + ' ' + $line) -Encoding ASCII
  } catch { }
}

function Test-RedisProbe([bool]$useTls) {
  $tcp = $null
  $ssl = $null
  $stream = $null
  try {
    $tcp = New-Object System.Net.Sockets.TcpClient
    $ar = $tcp.BeginConnect($TargetHost, $TargetPort, $null, $null)
    if (-not $ar.AsyncWaitHandle.WaitOne(3000)) { return $false }
    $tcp.EndConnect($ar)
    $tcp.ReceiveTimeout = 5000
    $tcp.SendTimeout = 5000
    $stream = $tcp.GetStream()
    if ($useTls) {
      $cb = [System.Net.Security.RemoteCertificateValidationCallback] { param($a, $b, $c, $d) return $true }
      $ssl = New-Object System.Net.Security.SslStream($stream, $false, $cb)
      $ssl.ReadTimeout = 5000
      $ssl.WriteTimeout = 5000
      $ssl.AuthenticateAsClient($TargetHost)
      $stream = $ssl
    }
    $buf = [Text.Encoding]::ASCII.GetBytes("PING`r`n")
    $stream.Write($buf, 0, $buf.Length)
    $stream.Flush()
    $rb = New-Object byte[] 256
    $n = $stream.Read($rb, 0, 256)
    if ($n -le 0) { return $false }
    $resp = [Text.Encoding]::ASCII.GetString($rb, 0, $n).Trim()
    if ($resp.Length -lt 1) { return $false }
    # '+PONG' (no auth) or '-NOAUTH ...' both prove the backend is alive.
    return $true
  } catch {
    return $false
  } finally {
    if ($null -ne $ssl) { try { $ssl.Dispose() } catch { } }
    if ($null -ne $tcp) { try { $tcp.Close() } catch { } }
  }
}

function Test-Redis {
  # Plain first (cheap, covers any future non-TLS listener), then TLS.
  if (Test-RedisProbe $false) { return $true }
  if (Test-RedisProbe $true) { return $true }
  return $false
}

function Send-AlertMail([string]$subject, [string]$body) {
  if (-not (Test-Path -LiteralPath $CredFile)) { Write-Log 'MAIL-SKIP cred_absent'; return $false }
  $code = ''
  try { $code = ([IO.File]::ReadAllText($CredFile, [Text.Encoding]::ASCII)).Trim() } catch { $code = '' }
  if (-not $code) { Write-Log 'MAIL-SKIP cred_empty'; return $false }
  $msg = $null
  $cli = $null
  try {
    $msg = New-Object System.Net.Mail.MailMessage($MailFrom, $MailTo, $subject, $body)
    $msg.BodyEncoding = [Text.Encoding]::UTF8
    $cli = New-Object System.Net.Mail.SmtpClient($SmtpHost, $SmtpPort)
    $cli.EnableSsl = $true
    $cli.Timeout = 25000
    $cli.Credentials = New-Object System.Net.NetworkCredential($MailFrom, $code)
    $cli.Send($msg)
    Write-Log 'MAIL-OK'
    return $true
  } catch {
    Write-Log ('MAIL-FAIL ' + $_.Exception.Message)
    return $false
  } finally {
    if ($null -ne $msg) { try { $msg.Dispose() } catch { } }
    if ($null -ne $cli) { try { $cli.Dispose() } catch { } }
  }
}

function Queue-Pending([string]$state, [string]$detail) {
  try {
    $ts = (Get-Date).ToString('yyyy-MM-dd HH:mm:ss')
    [IO.File]::WriteAllText($PendingFile, ($state + '|' + $detail + '|' + $ts), [Text.Encoding]::ASCII)
  } catch { }
}

function Flush-Pending {
  if (-not (Test-Path -LiteralPath $PendingFile)) { return }
  $raw = ''
  try { $raw = ([IO.File]::ReadAllText($PendingFile, [Text.Encoding]::ASCII)).Trim() } catch { return }
  if (-not $raw) { return }
  $parts = $raw.Split('|')
  $st = [string]$parts[0]
  $dt = [string]$parts[1]
  $ts = [string]$parts[2]
  if ($st -eq 'DOWN') {
    $subj = '[JFS ALERT] ' + $HostTag + ' metadata Redis ' + $TargetPort + ' DOWN'
    $body = 'Host: ' + $HostTag + "`r`nTarget: " + $TargetHost + ':' + $TargetPort + "`r`nDetected: " + $ts + "`r`nDetail: " + $dt + "`r`n`r`nThe metadata Redis on ECS-A is not answering PING through the tunnel." + "`r`nMounts and collab writes fail until it is back. Please check the box." + "`r`nA recovery mail follows automatically."
  } else {
    $subj = '[JFS RECOVERED] ' + $HostTag + ' metadata Redis ' + $TargetPort + ' UP'
    $body = 'Host: ' + $HostTag + "`r`nTarget: " + $TargetHost + ':' + $TargetPort + "`r`nDetected: " + $ts + "`r`nDetail: " + $dt + "`r`n`r`nThe metadata Redis is answering again. No action needed."
  }
  if (Send-AlertMail $subj $body) {
    try { Remove-Item -LiteralPath $PendingFile -Force } catch { }
  }
}

try {
  if (-not (Test-Path -LiteralPath $AlarmDir)) { New-Item -ItemType Directory -Force -Path $AlarmDir | Out-Null }
} catch { }

$up = Test-Redis
$new = 'DOWN'
if ($up) { $new = 'UP' }
$detail = 'probe'
if ($up) { $detail = 'ping-ok' }

$prev = ''
if (Test-Path -LiteralPath $StateFile) {
  try { $prev = ([IO.File]::ReadAllText($StateFile, [Text.Encoding]::ASCII)).Trim() } catch { $prev = '' }
}

if (-not $prev) {
  try { [IO.File]::WriteAllText($StateFile, $new, [Text.Encoding]::ASCII) } catch { }
  Write-Log ('STATE init ' + $new + ' detail=' + $detail)
  if ($new -eq 'DOWN') { Queue-Pending $new $detail; Flush-Pending }
  exit 0
}

if ($new -eq $prev) {
  # Steady state: only retry a stranded alert, never send a fresh one.
  Flush-Pending
  exit 0
}

try { [IO.File]::WriteAllText($StateFile, $new, [Text.Encoding]::ASCII) } catch { }
Write-Log ('STATE ' + $prev + '->' + $new + ' detail=' + $detail)
Queue-Pending $new $detail
Flush-Pending
exit 0
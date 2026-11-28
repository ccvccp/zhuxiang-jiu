# ta_repair_tunnel_v2.ps1 -- emergency repair for a wedged PC->ECS reverse tunnel
# FOR  : the two ECS boxes whose fleet manifests went STALE (zombie sshd -R
#        forward holds 127.0.0.1:2224/2225, so the PC-side 'ssh -R' task with
#        ExitOnForwardFailure=yes can never rebind).
# WHAT : [0] preflight  [1] detect tunnel port from rclone.conf
#        [2] level1: kill stale sshd -R/-z sessions
#        [3] level2: Restart-Service sshd (drops any SSH session on this box!)
#        [4] wait for the PC-side tunnel task to reconnect (banner probe)
#        [5] kick tra_agent_daemon so the manifest is republished at once
#        [6] install a resident TunnelWatchdog task (same repair logic as the
#            main box's ecs_watchdog, mount-free) so this never wedges again
# RUN  : Aliyun console -> instance -> Send Command (cloud assistant, PowerShell)
#        or Workbench admin PowerShell. Re-running is safe (idempotent).
# NOTE : step [3] restarts sshd. If you are ON this box through SSH the session
#        drops -- prefer cloud assistant / VNC / Workbench-over-HTTPS.
# EXIT : 0 repaired   1 tunnel ok but watchdog install failed
#        3 port detection failed   10 PC did not reconnect within WaitSeconds
#        20 not elevated / sshd missing
# Keep this file pure ASCII: PowerShell 5.1 decodes BOM-less .ps1 as ANSI.
param(
    [int]$WaitSeconds = 300,
    [switch]$NoWatchdog
)

$ErrorActionPreference = 'Continue'
$ProgressPreference    = 'SilentlyContinue'

$TunnelTask   = 'tra_agent_daemon'
$WatchdogName = 'TunnelWatchdog'
$WatchdogPs1  = 'C:\mnt\tunnel_watchdog.ps1'
$ConfSys      = 'C:\Windows\system32\config\systemprofile\AppData\Roaming\rclone\rclone.conf'
$ConfUser     = Join-Path $env:APPDATA 'rclone\rclone.conf'

$CN       = -join ([char]0x7F51,[char]0x7AD9,[char]0x67B6,[char]0x6784,[char]0x8BBE,[char]0x8BA1)
$SyncDir  = 'C:\' + $CN + '\.trae-sync'
$Manifest = Join-Path $SyncDir ('manifest-ecs-' + $env:COMPUTERNAME + '.json')

function Say([string]$m) { Write-Output ('[REPAIR] ' + $m) }
function Fail([int]$c, [string]$m) { Write-Output ('[REPAIR] FAIL ' + $m); exit $c }

# ------------------------------------------------------------------ [0] ----
$principal = [Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()
if (-not $principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) { Fail 20 'run as Administrator/SYSTEM' }
$svc = Get-Service -Name sshd -ErrorAction SilentlyContinue
if (-not $svc) { Fail 20 'service "sshd" is not installed' }
Say ('[0] host={0} sshd={1} elevation ok' -f $env:COMPUTERNAME, $svc.Status)

# banner probe: 'ok' | 'noport' (nothing listens / connect fails) | 'badbanner'
# (TCP accepted but no SSH banner => zombie -R forward)
function Test-Banner([int]$Port) {
    $c = $null; $r = $null
    try {
        $c = New-Object Net.Sockets.TcpClient
        $r = $c.BeginConnect('127.0.0.1', $Port, $null, $null)
        if (-not $r.AsyncWaitHandle.WaitOne(4000)) { return 'noport' }
        try { $c.EndConnect($r) } catch { return 'noport' }
        try {
            $s = $c.GetStream(); $s.ReadTimeout = 3000
            $buf = New-Object byte[] 64
            $n = $s.Read($buf, 0, 64)
        } catch { return 'badbanner' }
        if ($n -gt 0 -and [Text.Encoding]::ASCII.GetString($buf, 0, [Math]::Min($n, 32)) -match 'SSH') { return 'ok' }
        return 'badbanner'
    } catch { return 'noport' }
    finally {
        if ($r) { try { $r.AsyncWaitHandle.Close() } catch { } }
        if ($c) { try { $c.Close(); $c.Dispose() } catch { } }
    }
}

# ------------------------------------------------------------------ [1] ----
$Port = 0
foreach ($cfg in @($ConfSys, $ConfUser)) {
    if ($Port -gt 0) { break }
    if (-not [IO.File]::Exists($cfg)) { continue }
    $inPc = $false
    foreach ($l in [IO.File]::ReadAllLines($cfg)) {
        if ($l -match '^\s*\[pc\]\s*$') { $inPc = $true; continue }
        if ($l -match '^\s*\[' -and $inPc) { break }
        if ($inPc -and $l -match '^\s*port\s*=\s*(\d+)') { $Port = [int]$Matches[1]; break }
    }
    if ($Port -gt 0) { Say ('[1] port {0} from {1}' -f $Port, $cfg) }
}
if ($Port -le 0) {
    # conf missing: prefer whichever port has a LISTENER -- a zombie forward
    # (badbanner) never answers a banner probe but still holds the port.
    foreach ($cand in @(2225, 2224)) {
        if (Get-NetTCPConnection -State Listen -LocalPort $cand -ErrorAction SilentlyContinue) { $Port = $cand; break }
    }
    if ($Port -le 0) { $Port = 2225 }
    Say ('[1] conf has no [pc] port, using listener/default: {0}' -f $Port)
}

$before = Test-Banner $Port
Say ('[1] tunnel 127.0.0.1:{0} banner BEFORE repair = {1}' -f $Port, $before)
if ($before -eq 'ok') { Say '[1] tunnel already healthy -- only ensuring watchdog below' }

# ------------------------------------------------------------------ [2] ----
function Repair-Sessions([string]$tunState) {
    $killed = 0
    $listeners = @{}
    foreach ($l in (Get-NetTCPConnection -State Listen -LocalPort $Port -ErrorAction SilentlyContinue)) {
        if ($l.OwningProcess) { $listeners[[int]$l.OwningProcess] = $true }
    }
    foreach ($sp in (Get-CimInstance Win32_Process -Filter "Name='sshd.exe'" -ErrorAction SilentlyContinue |
                     Where-Object { $_.CommandLine -match '\s-[Rz]\s*$' })) {
        if ($listeners.ContainsKey([int]$sp.ProcessId) -and $tunState -ne 'badbanner') { continue }
        try { Stop-Process -Id $sp.ProcessId -Force -ErrorAction Stop; $killed++ } catch { }
    }
    Say ('[2] level1: killed {0} sshd -R/-z session(s) (tunnel={1})' -f $killed, $tunState)
}
if ($before -ne 'ok') { Repair-Sessions $before; Start-Sleep -Seconds 4 }

# ------------------------------------------------------------------ [3] ----
if ($before -ne 'ok') {
    try {
        Restart-Service sshd -Force -ErrorAction Stop
        Say '[3] level2: sshd restarted (PC tunnel task should rebind now)'
    } catch { Say ('[3] WARN: sshd restart failed: {0}' -f $_.Exception.Message) }
    Start-Sleep -Seconds 10
}

# ------------------------------------------------------------------ [4] ----
$up = $false
if ((Test-Banner $Port) -eq 'ok') { $up = $true; Say '[4] tunnel is up immediately' }
if (-not $up) {
    Say ('[4] waiting up to {0}s for the PC-side tunnel task to reconnect ...' -f $WaitSeconds)
    $deadline = (Get-Date).AddSeconds($WaitSeconds)
    $lastNote = (Get-Date).AddSeconds(-30)
    while ((Get-Date) -lt $deadline) {
        if ((Test-Banner $Port) -eq 'ok') { $up = $true; break }
        if (((Get-Date) - $lastNote).TotalSeconds -ge 30) {
            Say ('[4] still waiting ... {0}s left' -f [int]($deadline - (Get-Date)).TotalSeconds)
            $lastNote = Get-Date
        }
        Start-Sleep -Seconds 5
    }
}

# ------------------------------------------------------------------ [6] ----
# watchdog install runs BEFORE the hard exit so a not-yet-reconnected box
# still gets the resident reaper; it will finish the job on its own.
$wdOk = $false
if (-not $NoWatchdog) {
    if (-not [IO.Directory]::Exists('C:\mnt')) { New-Item -ItemType Directory -Force -Path 'C:\mnt' | Out-Null }
    $wd = @'
# tunnel_watchdog.ps1 -- resident zombie -R forward reaper for this ECS box.
# Same escalation as the main box ecs_watchdog, minus mount supervision:
#   bad banner/noport for 3 probes -> kill stale sshd -R/-z sessions (level1)
#   bad for 5 probes               -> Restart-Service sshd (level2) so the
#                                     PC-side persistent 'ssh -R' task rebinds
# It never touches rclone, mounts or other scheduled tasks. ASCII only.
$log      = 'C:\mnt\tunnel_watchdog.log'
$lockPath = 'C:\mnt\tunnel_watchdog.lock'
$port     = __PORT__

$script:lock = $null
try {
  $script:lock = New-Object System.IO.FileStream($lockPath, [System.IO.FileMode]::OpenOrCreate, [System.IO.FileAccess]::ReadWrite, [System.IO.FileShare]::None)
} catch [System.IO.IOException] { exit 0 }
catch { }

function Write-Log([string]$msg) {
  try {
    if ([IO.File]::Exists($log) -and (Get-Item $log).Length -gt 1MB) { [IO.File]::WriteAllText($log, '') }
    [IO.File]::AppendAllText($log, ('{0} {1}' -f (Get-Date -Format 'yyyy-MM-dd HH:mm:ss'), $msg) + "`r`n")
  } catch { }
}

function Test-Tunnel {
  $c = $null; $r = $null
  try {
    $c = New-Object Net.Sockets.TcpClient
    $r = $c.BeginConnect('127.0.0.1', $port, $null, $null)
    if (-not $r.AsyncWaitHandle.WaitOne(4000)) { return 'noport' }
    try { $c.EndConnect($r) } catch { return 'noport' }
    try {
      $s = $c.GetStream(); $s.ReadTimeout = 3000
      $buf = New-Object byte[] 64
      $n = $s.Read($buf, 0, 64)
    } catch { return 'badbanner' }
    if ($n -gt 0 -and [Text.Encoding]::ASCII.GetString($buf, 0, [Math]::Min($n, 32)) -match 'SSH') { return 'ok' }
    return 'badbanner'
  } catch { return 'noport' }
  finally {
    if ($r) { try { $r.AsyncWaitHandle.Close() } catch { } }
    if ($c) { try { $c.Close(); $c.Dispose() } catch { } }
  }
}

function Repair-Sessions([string]$tunState) {
  $killed = 0
  $listeners = @{}
  foreach ($l in (Get-NetTCPConnection -State Listen -LocalPort $port -ErrorAction SilentlyContinue)) {
    if ($l.OwningProcess) { $listeners[[int]$l.OwningProcess] = $true }
  }
  foreach ($sp in (Get-CimInstance Win32_Process -Filter "Name='sshd.exe'" -ErrorAction SilentlyContinue |
                   Where-Object { $_.CommandLine -match '\s-[Rz]\s*$' })) {
    if ($listeners.ContainsKey([int]$sp.ProcessId) -and $tunState -ne 'badbanner') { continue }
    try { Stop-Process -Id $sp.ProcessId -Force -ErrorAction Stop; $killed++ } catch { }
  }
  if ($killed -gt 0) { Write-Log "level1: killed $killed sshd session(s) (tunnel=$tunState)" }
  Start-Sleep -Seconds 4
}

function Restart-Sshd {
  try {
    Restart-Service sshd -Force -ErrorAction Stop
    Write-Log 'level2: Restart-Service sshd -Force done (PC reverse-tunnel task should reconnect)'
  } catch {
    Write-Log "level2: sshd restart failed: $($_.Exception.Message)"
  }
  Start-Sleep -Seconds 10
}

Write-Log ('tunnel watchdog started (port {0})' -f $port)
$tunBad = 0; $cycle = 0; $lastTun = ''
while ($true) {
  $cycle++
  $tun = Test-Tunnel
  if ($tun -ne $lastTun) { Write-Log "tunnel=$tun"; $lastTun = $tun }
  if ($tun -eq 'ok') {
    if ($tunBad -gt 0) { Write-Log "tunnel recovered (after $tunBad bad probes)" }
    $tunBad = 0
  } else {
    $tunBad++
    if ($tunBad -eq 3) { Repair-Sessions $tun }
    elseif ($tunBad -eq 5) { Restart-Sshd }
    elseif ($tunBad -ge 8) { Repair-Sessions $tun; $tunBad = 0 }
  }
  if (($cycle % 30) -eq 0) { Write-Log "heartbeat cycle=$cycle tunnel=$tun" }
  Start-Sleep -Seconds 60
}
'@
    $wd = $wd.Replace('__PORT__', [string]$Port)
    try {
        [IO.File]::WriteAllText($WatchdogPs1, $wd, (New-Object System.Text.ASCIIEncoding))
        $action = New-ScheduledTaskAction -Execute 'powershell.exe' -Argument ('-NoProfile -ExecutionPolicy Bypass -File "{0}"' -f $WatchdogPs1)
        $trigger = New-ScheduledTaskTrigger -Once -At (Get-Date).AddSeconds(30) -RepetitionInterval (New-TimeSpan -Minutes 1) -RepetitionDuration (New-TimeSpan -Days 3650)
        $p = New-ScheduledTaskPrincipal -UserId 'SYSTEM' -RunLevel Highest
        Register-ScheduledTask -TaskName $WatchdogName -Action $action -Trigger $trigger -Principal $p -Force -ErrorAction Stop | Out-Null
        Start-ScheduledTask -TaskName $WatchdogName -ErrorAction SilentlyContinue
        $t = Get-ScheduledTask -TaskName $WatchdogName -ErrorAction SilentlyContinue
        if ($t -and $t.State -ne 'Disabled') { $wdOk = $true; Say ('[6] {0} installed and started ({1})' -f $WatchdogName, $t.State) }
    } catch { Say ('[6] WARN: watchdog install failed: {0}' -f $_.Exception.Message) }
} else { Say '[6] watchdog skipped (-NoWatchdog)' }

# ------------------------------------------------------------------ [4] ----
if (-not $up) {
    Say ('[4] FAIL tunnel still down after {0}s. Watchdog={1}. It will keep retrying.' -f $WaitSeconds, $wdOk)
    if (-not $wdOk) { Fail 10 'PC tunnel did not reconnect (watchdog NOT installed)' }
    Fail 10 'PC tunnel did not reconnect yet (watchdog installed, will auto-recover)'
}

# ------------------------------------------------------------------ [5] ----
# rebuild the rclone mount: on these boxes the mount is a bare process with
# no supervisor task, so if it died with the tunnel nothing restarts it and
# the manifest write would keep failing even with a healthy tunnel.
# NOTE: probing a wedged WinFsp volume can HANG the caller, so every file
# check on the mount runs in a child process with a timeout.
function Test-FileSafe([string]$Path) {
    $code = "try { if ([IO.File]::Exists('" + $Path + "')) { exit 0 } else { exit 2 } } catch { exit 1 }"
    $b64 = [Convert]::ToBase64String([Text.Encoding]::Unicode.GetBytes($code))
    try {
        $p = Start-Process -FilePath 'powershell.exe' -ArgumentList '-NoProfile','-ExecutionPolicy','Bypass','-EncodedCommand',$b64 -PassThru -WindowStyle Hidden
        if (-not $p.WaitForExit(15000)) { try { $p.Kill() } catch { }; return $null }
        if ($p.ExitCode -eq 0) { return $true }
        if ($p.ExitCode -eq 2) { return $false }
        return $null
    } catch { return $null }
}

$RcExe = 'C:\mnt\rclone\rclone.exe'
if (-not [IO.File]::Exists($RcExe)) { $RcExe = 'rclone' }
$MountDir  = 'C:\' + $CN
$KnownFile = $MountDir + '\zhuxiang-jiu\deploy\trae_agent\ta_config.json'
$mntOk = Test-FileSafe $KnownFile
if ($mntOk -eq $true) {
    Say '[5] mount already healthy (known file visible) - skipping rebuild'
} else {
    Say ('[5] mount probe = {0} - rebuilding' -f $mntOk)
    $killed = 0
    foreach ($p in (Get-CimInstance Win32_Process -Filter "Name='rclone.exe'" -ErrorAction SilentlyContinue |
                    Where-Object { $_.CommandLine -match 'mount' })) {
        try { Stop-Process -Id $p.ProcessId -Force -ErrorAction Stop; $killed++ } catch { }
    }
    if ($killed -gt 0) { Say ('[5] stopped {0} old rclone mount process(es)' -f $killed); Start-Sleep -Seconds 2 }
    if (-not [IO.Directory]::Exists($MountDir)) { New-Item -ItemType Directory -Force -Path $MountDir | Out-Null }
    Start-Process -FilePath $RcExe -ArgumentList @(
        'mount', ('pc:/D:/' + $CN), $MountDir,
        '--network-mode', '--vfs-cache-mode', 'full',
        '--dir-cache-time', '10s', '--volname', 'PC_WebArch',
        '--log-file', 'C:\mnt\rclone-mount.log', '--log-level', 'INFO'
    ) -WindowStyle Hidden
    Say '[5] rclone mount restarted, waiting 12s for first visibility ...'
    Start-Sleep -Seconds 12
    Say ('[5] known file visible after rebuild = {0}' -f (Test-FileSafe $KnownFile))
}

Say '[5] kicking tra_agent_daemon for an immediate manifest publish ...'
try { Start-ScheduledTask -TaskName $TunnelTask -ErrorAction Stop } catch { Say ('[5] WARN: cannot start {0}: {1}' -f $TunnelTask, $_.Exception.Message) }

$mfState = 'unknown'
$deadline = (Get-Date).AddSeconds(180)
while ((Get-Date) -lt $deadline) {
    # read the manifest from a child process: a wedged mount must not hang us
    $code = "try { `$j = [IO.File]::ReadAllText('" + $Manifest + "') | ConvertFrom-Json; `$age = (([DateTime]::Now.ToUniversalTime()) - [DateTime]::Parse(`$j.ts, [Globalization.CultureInfo]::InvariantCulture, 'AssumeUniversal, AdjustToUniversal')).TotalMinutes; if (`$age -lt 15) { exit 0 } else { exit 2 } } catch { exit 1 }"
    $b64 = [Convert]::ToBase64String([Text.Encoding]::Unicode.GetBytes($code))
    try {
        $p = Start-Process -FilePath 'powershell.exe' -ArgumentList '-NoProfile','-ExecutionPolicy','Bypass','-EncodedCommand',$b64 -PassThru -WindowStyle Hidden
        if ($p.WaitForExit(20000)) {
            if ($p.ExitCode -eq 0) { $mfState = 'fresh'; break }
            $mfState = ('not-fresh(rc={0})' -f $p.ExitCode)
        } else { try { $p.Kill() } catch { }; $mfState = 'probe-timeout' }
    } catch { $mfState = 'probe-error' }
    Start-Sleep -Seconds 15
}
Say ('[5] manifest {0} : {1}' -f $Manifest, $mfState)

Say '-----------------------------------------------------------------'
Say ('  tunnel port : {0}   banner: ok' -f $Port)
Say ('  watchdog    : {0}' -f $wdOk)
Say ('  manifest    : {0}' -f $mfState)
Say '  fleet status on the main box converges to ok=4 within ~30 min.'
if (-not $wdOk) { Fail 1 'tunnel repaired but watchdog NOT installed' }
exit 0

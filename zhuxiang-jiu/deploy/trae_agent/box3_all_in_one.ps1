<#
  box3 (8.141.114.98) ALL-IN-ONE setup  -  run ON box3, in an ELEVATED PowerShell.

  Does everything, in order:
    [A] preflight (elevation, rclone, key file, sshd)
    [B] authorize the PC tunnel account "pcshare" (former "step 3.5")
    [C] pick a working tunnel port (2225 preferred, 2224 accepted if alive),
        write the [pc] section into rclone.conf (user profile AND SYSTEM profile)
    [D] wait for the PC reverse tunnel, restart the mount at the shared folder,
        verify a known file is visible
    [E] run ta_bootstrap_ecs.ps1 from the mount, then print final status

  Idempotent: safe to re-run any number of times.
  If it exits 10 (PC tunnel not up yet), start the tunnel on the PC and re-run.

  Exit codes:
      0   fully done
      4   not elevated
      1   public key fingerprint mismatch
      2   sshd_config rejected by sshd -T (rolled back) / sshd not running
      3   account or group problem
      5   sshd binaries/service missing
     10   PC tunnel (127.0.0.1:2225) never came up - conf is ready, re-run later
     20   mount started but verification failed (see C:\mnt\rclone-mount.log)
     30   ta_bootstrap_ecs.ps1 failed (its exit code is printed)

  NOTE: step [B] restarts the sshd service. If you are connected to box3 via
        SSH right now, that session will drop - prefer a console/RDP window.
#>

param([int]$WaitSeconds = 900)

$ErrorActionPreference = 'Stop'
$ProgressPreference    = 'SilentlyContinue'

# ------------------------------------------------------------- constants ----
$TunnelUser = 'pcshare'
$KeyPath    = 'C:\ProgramData\ssh\pcshare_authorized_keys'
$CfgPath    = 'C:\ProgramData\ssh\sshd_config'
$KeyLine    = 'ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIPq/ybgO7LlAlewfyzBLGDORyJhC67jhd8Nll8oLf2n+ pc-pcshare-sftp'
$KeyFpr     = 'SHA256:OWAtInZNxmVEzeMPZHyWYYoj2d+9P96JjGwsyV91v48'
$SshdExe    = Join-Path $env:WINDIR 'System32\OpenSSH\sshd.exe'
$SshKeygen  = Join-Path $env:WINDIR 'System32\OpenSSH\ssh-keygen.exe'
$AdminSid   = 'S-1-5-32-544'
$SystemSid  = 'S-1-5-18'
$Ascii      = New-Object System.Text.ASCIIEncoding

$CN       = -join @([char]0x7F51,[char]0x7AD9,[char]0x67B6,[char]0x6784,[char]0x8BBE,[char]0x8BA1)
$MountDir = 'C:\' + $CN
$RcExe    = 'C:\mnt\rclone\rclone.exe'
if (-not [System.IO.File]::Exists($RcExe)) { $RcExe = 'rclone' }
$KeyFileEcs = 'C:\mnt\ecs2pc_key'
$ConfUser   = Join-Path $env:APPDATA 'rclone\rclone.conf'
$ConfSys    = 'C:\Windows\system32\config\systemprofile\AppData\Roaming\rclone\rclone.conf'
$KnownFile  = $MountDir + '\zhuxiang-jiu\deploy\trae_agent\ta_config.json'
$BootStrap  = $MountDir + '\zhuxiang-jiu\deploy\trae_agent\ta_bootstrap_ecs.ps1'
$PcTunnelCmd = 'ssh -N -R 2225:127.0.0.1:22 -o ServerAliveInterval=30 -o ServerAliveCountMax=3 -o ExitOnForwardFailure=yes pcshare@8.141.114.98'

function Say([string]$m) { Write-Output ('[AIO] ' + $m) }
function Fail([int]$code, [string]$m) { Write-Output ('[AIO] FAIL ' + $m); exit $code }
function Q([string]$n) { if ($n -match '\s') { return ('"' + $n + '"') } return $n }

function Test-LocalPort([int]$Port) {
    $c = New-Object System.Net.Sockets.TcpClient
    try {
        $ar = $c.BeginConnect('127.0.0.1', $Port, $null, $null)
        if ($ar.AsyncWaitHandle.WaitOne(1500) -and $c.Connected) { return $true }
        return $false
    } catch { return $false } finally { $c.Close() }
}

# writes/replaces the [pc] section in an rclone.conf; other sections preserved
function Write-PcConf([string]$Path, [int]$Port) {
    $dir = Split-Path $Path -Parent
    if (-not [System.IO.Directory]::Exists($dir)) {
        New-Item -ItemType Directory -Force -Path $dir | Out-Null
    }
    $lines = @()
    if ([System.IO.File]::Exists($Path)) { $lines = [System.IO.File]::ReadAllLines($Path) }
    $want = @(
        'type = sftp',
        'host = 127.0.0.1',
        ('port = ' + $Port),
        'user = ccvcc',
        ('key_file = ' + $KeyFileEcs),
        'shell_type = cmd',
        'md5sum_command = none',
        'sha1sum_command = none'
    )
    $start = -1; $end = -1
    for ($i = 0; $i -lt $lines.Count; $i++) {
        if ($start -lt 0 -and $lines[$i] -match '^\s*\[pc\]\s*$') { $start = $i }
        elseif ($start -ge 0 -and $lines[$i] -match '^\s*\[.*\]\s*$') { $end = $i; break }
    }
    $out = New-Object System.Collections.Generic.List[string]
    if ($start -ge 0) {
        if ($end -lt 0) { $end = $lines.Count }
        for ($i = 0; $i -lt $start; $i++) { $out.Add($lines[$i]) }
        $out.Add('[pc]')
        foreach ($w in $want) { $out.Add($w) }
        for ($i = $end; $i -lt $lines.Count; $i++) { $out.Add($lines[$i]) }
    } else {
        foreach ($l in $lines) { $out.Add($l) }
        if ($lines.Count -gt 0 -and $lines[$lines.Count - 1] -ne '') { $out.Add('') }
        $out.Add('[pc]')
        foreach ($w in $want) { $out.Add($w) }
    }
    if ([System.IO.File]::Exists($Path)) {
        Copy-Item -LiteralPath $Path -Destination ($Path + '.bak-' + (Get-Date -Format yyyyMMddHHmmss)) -Force
    }
    [System.IO.File]::WriteAllText($Path, (($out -join "`r`n") + "`r`n"), $Ascii)
}

# rclone connectivity test through a given port; returns $true when lsd works
function Test-PcViaPort([int]$Port) {
    if (-not (Test-LocalPort $Port)) { return $false }
    $probe = Join-Path $env:TEMP ('pc' + $Port + '.conf')
    Write-PcConf $probe $Port
    $save = $ErrorActionPreference
    $ErrorActionPreference = 'Continue'
    $null = & $RcExe lsd 'pc:/' --config $probe --contimeout 5s --max-depth 1
    $rc = $LASTEXITCODE
    $ErrorActionPreference = $save
    return ($rc -eq 0)
}

Say '================================================================='
Say ('host = ' + $env:COMPUTERNAME + '  user = ' + $env:USERNAME + '  ps = ' + $PSVersionTable.PSVersion)
Say ('mount dir = ' + $MountDir + '   wait = ' + $WaitSeconds + 's')
Say '================================================================='

# ------------------------------------------------------------------ [A] ----
$wi = [Security.Principal.WindowsIdentity]::GetCurrent()
$wp = New-Object Security.Principal.WindowsPrincipal($wi)
if (-not $wp.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {
    Fail 4 'not elevated - use "Run as administrator"'
}
Say ('[A] elevated as ' + $wi.Name)

if (-not [System.IO.File]::Exists($RcExe))     { Fail 5 ('rclone not found: ' + $RcExe) }
if (-not [System.IO.File]::Exists($KeyFileEcs)) { Fail 5 ('key file not found: ' + $KeyFileEcs) }
$svc = Get-Service -Name sshd -ErrorAction SilentlyContinue
if (-not $svc) { Fail 5 'service "sshd" is not installed' }
Say ('[A] sshd = ' + $svc.Status + '/' + $svc.StartType + '   rclone ok   key ok')

# ------------------------------------------------------------------ [B] ----
foreach ($p in @($SshdExe, $SshKeygen)) {
    if (-not [System.IO.File]::Exists($p)) { Fail 5 ('missing binary: ' + $p) }
}

$u = Get-LocalUser -Name $TunnelUser -ErrorAction SilentlyContinue
if (-not $u) {
    New-LocalUser -Name $TunnelUser -NoPassword -Description 'L2TP VPN + SMB account' | Out-Null
    Say ('[B] created local user ' + $TunnelUser)
} else {
    Say ('[B] local user ' + $TunnelUser + ' exists')
}
Enable-LocalUser -Name $TunnelUser
$u = Get-LocalUser -Name $TunnelUser -ErrorAction SilentlyContinue
if (-not $u -or -not $u.Enabled) { Fail 3 ('user ' + $TunnelUser + ' missing or disabled') }
Say ('[B] user enabled, sid = ' + $u.SID.Value)

$grp = @(Get-LocalGroup -ErrorAction SilentlyContinue | Where-Object { $_.Name -like '*penSSH*' })
if ($grp.Count -eq 0) {
    New-LocalGroup -Name 'OpenSSH Users' -Description 'OpenSSH Server Users group' | Out-Null
    Say '[B] created local group "OpenSSH Users" (was missing on this host)'
    $LoginGroup = 'OpenSSH Users'
} else {
    $LoginGroup = $grp[0].Name
}
Add-LocalGroupMember -Group $LoginGroup -Member $TunnelUser -ErrorAction SilentlyContinue
$members = @()
try { $members = @(Get-LocalGroupMember -Group $LoginGroup -ErrorAction Stop) } catch { $members = @() }
$isMember = $false
foreach ($m in $members) { if ($m.Name -like ('*\' + $TunnelUser)) { $isMember = $true } }
if (-not $isMember) { Fail 3 ('could not add ' + $TunnelUser + ' to ' + $LoginGroup) }
Say ('[B] member of "' + $LoginGroup + '"')

[System.IO.File]::WriteAllText($KeyPath, $KeyLine + "`r`n", $Ascii)
$fpText = ''
try {
    $fpText = ((@(& $SshKeygen -lf $KeyPath 2>&1)) | ForEach-Object { $_.ToString() }) -join ' | '
} catch { $fpText = 'ERR ' + $_.Exception.Message }
Say ('[B] fingerprint: ' + $fpText)
if ($fpText -notlike ('*' + $KeyFpr + '*')) { Fail 1 ('fingerprint is not ' + $KeyFpr) }

& icacls $KeyPath /inheritance:r | Out-Null
& icacls $KeyPath /grant ('*' + $u.SID.Value + ':(R)') | Out-Null
& icacls $KeyPath /grant ('*' + $AdminSid + ':(F)') | Out-Null
& icacls $KeyPath /grant ('*' + $SystemSid + ':(F)') | Out-Null
Say '[B] key file ACL applied (SID form)'

$lines = New-Object System.Collections.Generic.List[string]
foreach ($l in [System.IO.File]::ReadAllLines($CfgPath)) { $lines.Add($l) }
$allowIdx = -1; $firstMatchIdx = -1; $hasMatchUser = $false
for ($i = 0; $i -lt $lines.Count; $i++) {
    $l = $lines[$i]
    if ($allowIdx -lt 0 -and $l -match '^\s*AllowGroups\b') { $allowIdx = $i }
    if ($firstMatchIdx -lt 0 -and $l -match '^\s*Match\b')  { $firstMatchIdx = $i }
    if ($l -match ('^\s*Match\s+User\s+' + [regex]::Escape($TunnelUser) + '\s*$')) { $hasMatchUser = $true }
}
$adminGroup = 'Administrators'
$ag = @(Get-LocalGroup -ErrorAction SilentlyContinue | Where-Object { $_.SID.Value -eq $AdminSid })
if ($ag.Count -gt 0) { $adminGroup = $ag[0].Name }
$changed = $false
if ($allowIdx -ge 0) {
    $raw   = ($lines[$allowIdx] -replace '^\s*AllowGroups\s+', '')
    $names = @((($raw -replace '"', '').Trim() -split '\s+') | Where-Object { $_ -ne '' })
    if (-not ($names -contains $LoginGroup)) {
        $lines[$allowIdx] = $lines[$allowIdx].TrimEnd() + ' ' + (Q $LoginGroup)
        $changed = $true
        Say ('[B] AllowGroups <- appended ' + $LoginGroup)
    } else { Say ('[B] AllowGroups already lists ' + $LoginGroup) }
} else {
    $newLine = 'AllowGroups ' + (Q $adminGroup) + ' ' + (Q $LoginGroup)
    if ($firstMatchIdx -ge 0) { $lines.Insert($firstMatchIdx, $newLine) } else { $lines.Add($newLine) }
    $changed = $true
    Say ('[B] inserted global line: ' + $newLine)
}
if (-not $hasMatchUser) {
    $lines.Add('')
    $lines.Add('Match User ' + $TunnelUser)
    $lines.Add('    AuthorizedKeysFile ' + ($KeyPath -replace '\\', '/'))
    $changed = $true
    Say ('[B] appended Match User ' + $TunnelUser)
} else { Say ('[B] Match User ' + $TunnelUser + ' already present') }

$bak = $CfgPath + '.bak-' + (Get-Date -Format 'yyyyMMddHHmmss')
if ($changed) {
    Copy-Item -LiteralPath $CfgPath -Destination $bak -Force
    [System.IO.File]::WriteAllText($CfgPath, (($lines -join "`r`n") + "`r`n"), $Ascii)
    Say ('[B] sshd_config rewritten, backup: ' + $bak)
}

$testRc = 1; $testOut = @()
try {
    $testOut = @(& $SshdExe -T -f $CfgPath 2>&1)
    $testRc = $LASTEXITCODE
} catch { $testOut = @($_.Exception.Message); $testRc = 1 }
if ($testRc -ne 0) {
    foreach ($t in $testOut) { Say ('    sshd -T: ' + $t.ToString()) }
    if ($changed -and [System.IO.File]::Exists($bak)) {
        Copy-Item -LiteralPath $bak -Destination $CfgPath -Force
        Say '[B] ROLLBACK done'
    }
    Fail 2 'sshd -T rejected the configuration'
}
Say '[B] sshd -T ok'

Restart-Service -Name sshd -Force
Start-Sleep -Seconds 2
$svc = Get-Service -Name sshd
if ($svc.Status -ne 'Running') { Fail 2 ('sshd not running after restart (' + $svc.Status + ')') }
Say ('[B] sshd restarted, status = ' + $svc.Status)

# ------------------------------------------------------------------ [C] ----
$Port = 0
if (Test-PcViaPort 2225) { $Port = 2225; Say '[C] port 2225 already up and working' }
elseif (Test-PcViaPort 2224) { $Port = 2224; Say '[C] port 2224 is alive - reusing it (old tunnel)' }
else {
    Say '[C] no working tunnel yet (2224/2225 dead)'
    $Port = 2225
}

Write-PcConf $ConfUser $Port
Write-PcConf $ConfSys  $Port
Say ('[C] rclone.conf [pc] port=' + $Port + ' written to:')
Say ('    ' + $ConfUser)
Say ('    ' + $ConfSys)

# ------------------------------------------------------------------ [D] ----
if (-not (Test-PcViaPort $Port)) {
    Say '-----------------------------------------------------------------'
    Say ('[D] WAITING for the PC reverse tunnel (up to ' + $WaitSeconds + 's).')
    Say '     Start this ON THE PC now (any window, keep it running):'
    Say ('       ' + $PcTunnelCmd)
    Say '-----------------------------------------------------------------'
    $deadline = (Get-Date).AddSeconds($WaitSeconds)
    $up = $false
    $lastNote = (Get-Date).AddSeconds(-60)
    while ((Get-Date) -lt $deadline) {
        if (Test-PcViaPort $Port) { $up = $true; break }
        if (((Get-Date) - $lastNote).TotalSeconds -ge 60) {
            Say ('[D] still waiting ... ' + [int]($deadline - (Get-Date)).TotalSeconds + 's left')
            $lastNote = Get-Date
        }
        Start-Sleep -Seconds 5
    }
    if (-not $up) {
        Say '[D] tunnel never came up. Everything else is ready.'
        Say '     After starting the PC tunnel, RE-RUN this script - it will finish in ~1 min.'
        Fail 10 'PC tunnel not up (conf ready)'
    }
    Say '[D] tunnel is up'
}

$old = @(Get-CimInstance Win32_Process -Filter "Name='rclone.exe'" -ErrorAction SilentlyContinue |
         Where-Object { $_.CommandLine -match 'mount' })
foreach ($p in $old) {
    Say ('[D] stopping old rclone mount pid=' + $p.ProcessId)
    Stop-Process -Id $p.ProcessId -Force -ErrorAction SilentlyContinue
}
Start-Sleep -Seconds 2

if (-not [System.IO.Directory]::Exists($MountDir)) {
    New-Item -ItemType Directory -Force -Path $MountDir | Out-Null
}
$remoteRoot = 'pc:/D:/' + $CN
Start-Process -FilePath $RcExe -ArgumentList @(
    'mount', $remoteRoot, $MountDir,
    '--network-mode', '--vfs-cache-mode', 'full',
    '--dir-cache-time', '10s', '--volname', 'PC_WebArch',
    '--log-file', 'C:\mnt\rclone-mount.log', '--log-level', 'INFO'
) -WindowStyle Hidden
Say '[D] mount started, waiting 12s for first visibility ...'
Start-Sleep -Seconds 12

$dirOk  = [System.IO.Directory]::Exists($MountDir)
$fileOk = [System.IO.File]::Exists($KnownFile)
Say ('[D] mount dir visible = ' + $dirOk + '   known file visible = ' + $fileOk)
if (-not $fileOk) {
    if ([System.IO.File]::Exists('C:\mnt\rclone-mount.log')) {
        Say '----- last 20 lines of C:\mnt\rclone-mount.log -----'
        Get-Content 'C:\mnt\rclone-mount.log' -Tail 20 | ForEach-Object { Say ('    ' + $_) }
        Say '----------------------------------------------------'
    }
    Fail 20 'mount verification failed'
}

# ------------------------------------------------------------------ [E] ----
if (-not [System.IO.File]::Exists($BootStrap)) { Fail 20 ('bootstrap script not visible: ' + $BootStrap) }
Say '[E] running ta_bootstrap_ecs.ps1 (takes 1-3 min) ...'
$save = $ErrorActionPreference
$ErrorActionPreference = 'Continue'
& powershell.exe -NoProfile -ExecutionPolicy Bypass -File $BootStrap
$brc = $LASTEXITCODE
$ErrorActionPreference = $save
Say ('[E] bootstrap exit code = ' + $brc)
if ($brc -ne 0) { Fail 30 ('ta_bootstrap_ecs.ps1 failed with exit code ' + $brc) }

$task = Get-ScheduledTask -TaskName 'tra_agent_daemon' -ErrorAction SilentlyContinue
if ($task) { Say ('[E] scheduled task tra_agent_daemon = ' + $task.State) }
else { Say '[E] WARNING: scheduled task tra_agent_daemon not found' }

Say '-----------------------------------------------------------------'
Say 'RESULT: OK - box3 fully onboarded'
Say ('  tunnel port    : ' + $Port)
Say ('  mount point    : ' + $MountDir)
Say ('  rclone conf    : user + SYSTEM profiles, port ' + $Port)
Say ('  bootstrap      : rc=0')
Say 'The daemon (tra_agent_daemon, every 5 min) will publish the first'
Say 'manifest-ecs-<host>.json within ~5 minutes; after that the fleet'
Say 'status should show missing=0 / observed=4.'
Say '-----------------------------------------------------------------'
exit 0

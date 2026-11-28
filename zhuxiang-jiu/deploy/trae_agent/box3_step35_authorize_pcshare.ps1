<#
  box3 (8.141.114.98) STEP 3.5 - authorize the PC-side tunnel account "pcshare"
  -----------------------------------------------------------------------------
  Purpose : let the PC open the reverse tunnel
                ssh -R 2225:127.0.0.1:22 pcshare@8.141.114.98
            so that rclone on box3 can reach the PC sshd through 127.0.0.1:2225.

  Run in an ELEVATED PowerShell (Run as administrator):
      powershell -NoProfile -ExecutionPolicy Bypass -File "<mount>\zhuxiang-jiu\deploy\trae_agent\box3_step35_authorize_pcshare.ps1"
  (the mount on box3 is C:\<the shared folder name>, i.e. the rclone mount point)

  Idempotent : safe to run many times. Config file is backed up before any change
               and automatically restored when "sshd -T" rejects the new content.

  Exit codes :
      0  ok
      1  public key fingerprint mismatch (wrong/edited key file)
      2  sshd_config rejected by sshd -T (already rolled back) / sshd not running
      3  account or group problem (pcshare / OpenSSH Users)
      4  not elevated
      5  sshd binaries or service missing
#>

$ErrorActionPreference = 'Stop'
$ProgressPreference    = 'SilentlyContinue'

# ---------------------------------------------------------------- constants --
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

function Say([string]$m) { Write-Output ('[STEP35] ' + $m) }
function Fail([int]$code, [string]$m) { Write-Output ('[STEP35] FAIL ' + $m); exit $code }
function Q([string]$n) { if ($n -match '\s') { return ('"' + $n + '"') } return $n }

Say '================================================================='
Say ('host = ' + $env:COMPUTERNAME + '   user = ' + $env:USERNAME + '   ps = ' + $PSVersionTable.PSVersion)
Say '================================================================='

# ---------------------------------------------------- 0. elevation + preflight
$wi = [Security.Principal.WindowsIdentity]::GetCurrent()
$wp = New-Object Security.Principal.WindowsPrincipal($wi)
if (-not $wp.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {
    Fail 4 'not elevated - right-click PowerShell and choose "Run as administrator"'
}
Say ('[0] elevated as ' + $wi.Name)

foreach ($p in @($SshdExe, $SshKeygen)) {
    if (-not [System.IO.File]::Exists($p)) { Fail 5 ('missing binary: ' + $p) }
}
$svc = Get-Service -Name sshd -ErrorAction SilentlyContinue
if (-not $svc) { Fail 5 'service "sshd" is not installed' }
Say ('[0] sshd service = ' + $svc.Status + ' / ' + $svc.StartType)
if (-not [System.IO.File]::Exists($CfgPath)) { Fail 5 ('missing ' + $CfgPath) }

# ------------------------------------------------ 1. local account "pcshare" --
$u = Get-LocalUser -Name $TunnelUser -ErrorAction SilentlyContinue
if (-not $u) {
    New-LocalUser -Name $TunnelUser -NoPassword -Description 'L2TP VPN + SMB account' | Out-Null
    Say ('[1] created local user ' + $TunnelUser)
} else {
    Say ('[1] local user ' + $TunnelUser + ' already exists')
}
Enable-LocalUser -Name $TunnelUser
$u = Get-LocalUser -Name $TunnelUser -ErrorAction SilentlyContinue
if (-not $u) { Fail 3 ('cannot query local user ' + $TunnelUser) }
if (-not $u.Enabled) { Fail 3 ('user ' + $TunnelUser + ' is still disabled') }
Say ('[1] user enabled, sid = ' + $u.SID.Value)

# ------------------------------------- 2. membership of the ssh login group --
$grp = @(Get-LocalGroup -ErrorAction SilentlyContinue | Where-Object { $_.Name -like '*penSSH*' })
if ($grp.Count -eq 0) { Fail 3 'no *penSSH* local group found - is OpenSSH Server installed?' }
$LoginGroup = $grp[0].Name
Add-LocalGroupMember -Group $LoginGroup -Member $TunnelUser -ErrorAction SilentlyContinue
$members = @()
try { $members = @(Get-LocalGroupMember -Group $LoginGroup -ErrorAction Stop) } catch { $members = @() }
$isMember = $false
foreach ($m in $members) { if ($m.Name -like ('*\' + $TunnelUser)) { $isMember = $true } }
if (-not $isMember) { Fail 3 ('could not add ' + $TunnelUser + ' to group ' + $LoginGroup) }
Say ('[2] member of "' + $LoginGroup + '"')

# --------------------------- 3. write the authorized key + 4. assert hash -----
[System.IO.File]::WriteAllText($KeyPath, $KeyLine + "`r`n", $Ascii)
Say ('[3] wrote ' + $KeyPath + ' (' + ([System.IO.File]::ReadAllBytes($KeyPath)).Length + ' bytes)')

$fpText = ''
try {
    $fpText = ((@(& $SshKeygen -lf $KeyPath 2>&1)) | ForEach-Object { $_.ToString() }) -join ' | '
} catch { $fpText = 'ERR ' + $_.Exception.Message }
Say ('[4] ssh-keygen -lf => ' + $fpText)
if ($fpText -notlike ('*' + $KeyFpr + '*')) {
    Fail 1 ('key fingerprint is not ' + $KeyFpr)
}
Say '[4] fingerprint OK (ED25519 256)'

# ------------------------- 5. restrict the key file ACL (SID form, locale-free)
& icacls $KeyPath /inheritance:r | Out-Null
& icacls $KeyPath /grant ('*' + $u.SID.Value + ':(R)') | Out-Null
& icacls $KeyPath /grant ('*' + $AdminSid + ':(F)') | Out-Null
& icacls $KeyPath /grant ('*' + $SystemSid + ':(F)') | Out-Null
Say '[5] acl applied'
foreach ($a in @((Get-Acl -LiteralPath $KeyPath).Access)) {
    Say ('    ' + $a.IdentityReference.Value + ' : ' + $a.FileSystemRights + ' : ' + $a.AccessControlType)
}

# --------------------------------------- 6. sshd_config: AllowGroups + Match --
$lines = New-Object System.Collections.Generic.List[string]
foreach ($l in [System.IO.File]::ReadAllLines($CfgPath)) { $lines.Add($l) }

$allowIdx = -1
$firstMatchIdx = -1
$hasMatchUser = $false
for ($i = 0; $i -lt $lines.Count; $i++) {
    $l = $lines[$i]
    if ($allowIdx -lt 0 -and $l -match '^\s*AllowGroups\b')     { $allowIdx = $i }
    if ($firstMatchIdx -lt 0 -and $l -match '^\s*Match\b')      { $firstMatchIdx = $i }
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
        Say ('[6] AllowGroups <- appended ' + $LoginGroup)
    } else {
        Say ('[6] AllowGroups already lists ' + $LoginGroup)
    }
} else {
    $newLine = 'AllowGroups ' + (Q $adminGroup) + ' ' + (Q $LoginGroup)
    if ($firstMatchIdx -ge 0) { $lines.Insert($firstMatchIdx, $newLine) } else { $lines.Add($newLine) }
    $changed = $true
    Say ('[6] inserted global line: ' + $newLine)
}

if (-not $hasMatchUser) {
    $lines.Add('')
    $lines.Add('Match User ' + $TunnelUser)
    $lines.Add('    AuthorizedKeysFile ' + ($KeyPath -replace '\\', '/'))
    $changed = $true
    Say ('[6] appended Match User ' + $TunnelUser + ' block')
} else {
    Say ('[6] Match User ' + $TunnelUser + ' already present')
}

$bak = $CfgPath + '.bak-' + (Get-Date -Format 'yyyyMMddHHmmss')
if ($changed) {
    Copy-Item -LiteralPath $CfgPath -Destination $bak -Force
    Say ('[6] backup -> ' + $bak)
    [System.IO.File]::WriteAllText($CfgPath, (($lines -join "`r`n") + "`r`n"), $Ascii)
    Say '[6] sshd_config rewritten'
} else {
    Say '[6] sshd_config unchanged (nothing to write)'
}

# ------------------------------------- 7. validate config, rollback on error --
$testRc = 0
$testOut = @()
try {
    $testOut = @(& $SshdExe -T -f $CfgPath 2>&1)
    $testRc = $LASTEXITCODE
} catch {
    $testOut = @($_.Exception.Message)
    $testRc = 1
}
if ($testRc -ne 0) {
    foreach ($t in $testOut) { Say ('    sshd -T: ' + $t.ToString()) }
    if ($changed -and [System.IO.File]::Exists($bak)) {
        Copy-Item -LiteralPath $bak -Destination $CfgPath -Force
        Say '[7] ROLLBACK done - sshd_config restored from backup'
    }
    Fail 2 'sshd -T rejected the configuration'
}
Say '[7] sshd -T ok'

Restart-Service -Name sshd -Force
Start-Sleep -Seconds 2
$svc = Get-Service -Name sshd
Say ('[7] sshd service = ' + $svc.Status)
if ($svc.Status -ne 'Running') { Fail 2 'sshd did not come back after restart - check Event Log' }

# ---------------------------------------------------------- 8. self-inspection
$ctx = 'user=' + $TunnelUser + ',host=127.0.0.1,addr=127.0.0.1'
$effBase = @()
$effUser = @()
try {
    $effBase = @(& $SshdExe -T -f $CfgPath 2>&1)
    $effUser = @(& $SshdExe -T -f $CfgPath -C $ctx 2>&1)
} catch {
    Say ('[8] sshd -T -C failed: ' + $_.Exception.Message)
}
$want = @('allowgroups', 'authorizedkeysfile', 'pubkeyauthentication', 'passwordauthentication', 'permitrootlogin')
Say '[8] effective values (global):'
foreach ($t in $effBase) {
    $s = $t.ToString()
    foreach ($k in $want) { if ($s -match ('^' + $k + '\s')) { Say ('    ' + $s); break } }
}
Say ('[8] effective values for ' + $TunnelUser + ':')
foreach ($t in $effUser) {
    $s = $t.ToString()
    foreach ($k in $want) { if ($s -match ('^' + $k + '\s')) { Say ('    ' + $s); break } }
}

$listen22 = @(Get-NetTCPConnection -LocalPort 22 -State Listen -ErrorAction SilentlyContinue)
Say ('[8] tcp 22 listen = ' + $listen22.Count + '  (2 is normal: 0.0.0.0 + ::)')
$listen2225 = @(Get-NetTCPConnection -LocalPort 2225 -State Listen -ErrorAction SilentlyContinue)
Say ('[8] tcp 2225 listen = ' + $listen2225.Count + '  (0 expected until the PC tunnel is up)')

Say '-----------------------------------------------------------------'
Say 'RESULT: OK - box3 is ready to accept the PC reverse tunnel'
Say 'NEXT (on the PC, not here):'
Say '    ssh -N -R 2225:127.0.0.1:22 pcshare@8.141.114.98'
Say '    ssh pcshare@8.141.114.98 exit          (expect no password prompt)'
Say 'NEXT (on box3, rclone.conf [pc]):'
Say '    type = sftp / host = 127.0.0.1 / port = 2225'
Say '    user = ccvcc / key_file = C:\mnt\ecs2pc_key / shell_type = cmd'
Say '    md5sum_command = none / sha1sum_command = none'
Say '-----------------------------------------------------------------'
exit 0

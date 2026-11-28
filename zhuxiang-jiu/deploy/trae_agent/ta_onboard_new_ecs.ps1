# ta_onboard_new_ecs.ps1 -- one-shot onboarding for a brand new ECS box (V3.8)
# Run ON the new ECS box in an elevated PowerShell. It reproduces exactly the chain the
# existing boxes use:
#   PC --ssh -R <port>:127.0.0.1:22--> this box : rclone sftp mount --> W:
#
# Every stage is idempotent and re-runnable. -DryRun only reports, it never writes.
# Stages: 1 local prereq / 2 rclone exe / 3 WinFsp / 4 sftp keypair / 5 rclone.conf
#         6 tunnel reachability / 7 PC trust proof / 8 mount + watchdog tasks / 9 mount proof
#
# Exit: 0 ok / 1 local prereq failed / 2 rclone install failed / 3 mount failed
#       4 tunnel not reachable / 5 PC does not trust this box key / 6 task registration failed
# Pure ASCII on purpose: PS 5.1 parses BOM-less UTF-8 as ANSI, so the Chinese mount root is
# assembled from code points instead of literal characters.

param(
  [int]$TunnelPort = 2222,
  [string]$DriveLetter = 'W',
  [string]$PcUser = 'ccvcc',
  [string]$KeyFile = 'C:\mnt\ecs2pc_key',
  [string]$RcloneExe = 'C:\mnt\rclone\rclone.exe',
  [string]$CacheDir = 'C:\mnt\rc-cache',
  [string]$LogFile = 'C:\mnt\rclone-pc.log',
  [string]$PcPubKey = '',
  [switch]$SkipTask,
  [switch]$DryRun
)

$ErrorActionPreference = 'Continue'
$script:dry = [bool]$DryRun
$script:cnDir = -join ([char]0x7F51, [char]0x7AD9, [char]0x67B6, [char]0x6784, [char]0x8BBE, [char]0x8BA1)
$script:remotePath = 'pc:/D:/' + $script:cnDir
$script:drive = ($DriveLetter.TrimEnd(':') + ':')
$script:mountRoot = ($DriveLetter.TrimEnd(':') + ':\')

function Say([string]$s) {
  Write-Host ((Get-Date).ToString('HH:mm:ss') + ' ' + $s)
}
function Stop([string]$stage, [string]$msg, [int]$code) {
  Say ('RESULT=FAIL stage=' + $stage + ' detail=' + $msg + ' exit=' + $code)
  exit $code
}

Say ('TA-ONBOARD start host=' + [string]$env:COMPUTERNAME + ' dryrun=' + $script:dry + ' port=' + $TunnelPort)

# ---------------- stage 1: local prerequisites ----------------
$isAdmin = $false
try {
  $id = [Security.Principal.WindowsIdentity]::GetCurrent()
  $isAdmin = (New-Object Security.Principal.WindowsPrincipal($id)).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
} catch { $isAdmin = $false }
if (-not $isAdmin) { Stop 'prereq' 'not_elevated' 1 }
Say 'STAGE1 elevated=yes'

$disks = @()
try { $disks = @(Get-CimInstance Win32_LogicalDisk -ErrorAction Stop) } catch { $disks = @() }
$sysDisk = @($disks | Where-Object { [string]$_.DeviceID -eq 'C:' })
if ($sysDisk.Count -eq 0) { Stop 'prereq' 'c_volume_missing' 1 }
$letterTaken = @($disks | Where-Object { [string]$_.DeviceID -eq $script:drive })
Say ('STAGE1 c_ok size_gb=' + [math]::Round($sysDisk[0].Size / 1GB, 1) + ' target_letter_present=' + ($letterTaken.Count -gt 0))
if ($letterTaken.Count -gt 0) {
  $vn = [string]$letterTaken[0].VolumeName
  if ($vn -ne 'PC_WebArch') { Stop 'prereq' ('letter_in_use volume=' + $vn) 1 }
}

foreach ($d in @('C:\mnt', 'C:\mnt\rclone')) {
  if ([IO.Directory]::Exists($d)) { Say ('STAGE1 dir_ok ' + $d) }
  else {
    if ($script:dry) { Say ('STAGE1 would_create ' + $d) }
    else { [void][IO.Directory]::CreateDirectory($d); Say ('STAGE1 dir_created ' + $d) }
  }
}

# ---------------- stage 2: rclone executable ----------------
if ([IO.File]::Exists($RcloneExe)) {
  $ver = ''
  try { $ver = (& $RcloneExe version 2>&1 | Select-Object -First 1) } catch { $ver = 'unknown' }
  Say ('STAGE2 rclone_present ' + $ver)
} else {
  if ($script:dry) { Stop 'rclone' 'would_download_rclone' 2 }
  Say 'STAGE2 downloading rclone'
  $tmp = Join-Path $env:TEMP ('rc_' + (Get-Date).ToString('yyyyMMddHHmmss'))
  [void][IO.Directory]::CreateDirectory($tmp)
  $zip = Join-Path $tmp 'rclone.zip'
  try {
    Invoke-WebRequest -Uri 'https://downloads.rclone.org/rclone-current-windows-amd64.zip' -OutFile $zip -TimeoutSec 600 -UseBasicParsing
    $ex = Join-Path $tmp 'x'
    Add-Type -AssemblyName System.IO.Compression.FileSystem
    [IO.Compression.ZipFile]::ExtractToDirectory($zip, $ex)
    $found = @([IO.Directory]::GetFiles($ex, 'rclone.exe', [IO.SearchOption]::AllDirectories))
    if ($found.Count -lt 1) { Stop 'rclone' 'exe_not_in_archive' 2 }
    Copy-Item -LiteralPath $found[0] -Destination $RcloneExe -Force
    Say ('STAGE2 installed ' + $RcloneExe + ' ' + (New-Object IO.FileInfo($RcloneExe)).Length + 'B')
  } catch { Stop 'rclone' $_.Exception.Message 2 }
  finally { Remove-Item -LiteralPath $tmp -Recurse -Force -ErrorAction SilentlyContinue }
}

# ---------------- stage 3: WinFsp (the FUSE layer rclone mount needs) ----------------
# Detection note: the FUSE core is a kernel driver, NOT a Win32 service named "WinFsp".
# The only visible service is "WinFsp.Launcher"; a healthy box may also have no registry key.
# So: present = launcher service OR install dir OR (any) WinFsp* service.
$wlaunch = Get-Service -Name 'WinFsp.Launcher' -ErrorAction SilentlyContinue
$wany = @(Get-Service -ErrorAction SilentlyContinue | Where-Object { $_.Name -like 'WinFsp*' })
$wdir = [IO.Directory]::Exists('C:\Program Files (x86)\WinFsp')
if ($wlaunch -or $wdir -or $wany.Count -gt 0) {
  Say ('STAGE3 winfsp_present launcher=' + $(if ($wlaunch) { $wlaunch.Status.ToString() + '/' + $wlaunch.StartType.ToString() } else { 'none' }) + ' dir=' + $wdir + ' services=' + $wany.Count)
  if ($wlaunch -and $wlaunch.StartType -eq 'Disabled') { Say 'STAGE3 WARN launcher_disabled' }
} else { Stop 'winfsp' 'WinFsp_missing_install_msi_first' 2 }

# ---------------- stage 4: sftp keypair (this box -> PC identity) ----------------
$pubFile = $KeyFile + '.pub'
if ([IO.File]::Exists($KeyFile) -and [IO.File]::Exists($pubFile)) {
  Say 'STAGE4 keypair_present_reused'
} else {
  if ($script:dry) { Stop 'key' 'would_generate_keypair' 5 }
  $kg = @(& 'C:\Windows\System32\OpenSSH\ssh-keygen.exe' -t ed25519 -f $KeyFile -N '""' -C 'ecs-to-pc' 2>&1)
  foreach ($l in $kg) { Say ('STAGE4 keygen ' + $l) }
  if (-not [IO.File]::Exists($KeyFile)) { Stop 'key' 'keygen_failed' 5 }
}
$ic = @(& icacls $KeyFile /inheritance:r /grant 'BUILTIN\Administrators:F' /grant 'NT AUTHORITY\SYSTEM:F' 2>&1)
Say ('STAGE4 acl_applied lines=' + $ic.Count)
$pubText = ''
if ([IO.File]::Exists($pubFile)) { $pubText = ([IO.File]::ReadAllText($pubFile)).Trim() }
Say ('STAGE4 public_key=' + $pubText)

# Optional: trust a PC public key for the inbound reverse tunnel (PC authenticates into this box).
if ($PcPubKey) {
  $akf = Join-Path $env:ProgramData 'ssh\administrators_authorized_keys'
  if ($script:dry) { Say ('STAGE4 would_append_pc_key to ' + $akf) }
  else {
    $existing = ''
    if ([IO.File]::Exists($akf)) { $existing = [IO.File]::ReadAllText($akf) }
    if ($existing -notmatch [regex]::Escape($PcPubKey.Trim())) {
      $line = $PcPubKey.Trim() + "`r`n"
      [IO.File]::AppendAllText($akf, $line, [Text.Encoding]::ASCII)
      Say ('STAGE4 pc_key_appended ' + $akf)
    } else { Say 'STAGE4 pc_key_already_trusted' }
    [void](& icacls $akf /inheritance:r /grant 'BUILTIN\Administrators:F' /grant 'NT AUTHORITY\SYSTEM:F' 2>&1)
  }
}

# ---------------- stage 5: rclone remote definition ----------------
$confPath = Join-Path $env:APPDATA 'rclone\rclone.conf'
$confBody = "[pc]`r`n" +
            "type = sftp`r`n" +
            "host = 127.0.0.1`r`n" +
            "port = " + $TunnelPort + "`r`n" +
            "user = " + $PcUser + "`r`n" +
            "key_file = " + $KeyFile + "`r`n" +
            "shell_type = cmd`r`n" +
            "md5sum_command = none`r`n" +
            "sha1sum_command = none`r`n"
if ($script:dry) {
  Say ('STAGE5 would_write ' + $confPath + ' port=' + $TunnelPort)
} else {
  $cdir = Split-Path -Parent $confPath
  if (-not [IO.Directory]::Exists($cdir)) { [void][IO.Directory]::CreateDirectory($cdir) }
  if ([IO.File]::Exists($confPath)) { Copy-Item -LiteralPath $confPath -Destination ($confPath + '.bak-' + (Get-Date).ToString('yyyyMMddHHmmss')) -Force }
  [IO.File]::WriteAllText($confPath, $confBody, [Text.Encoding]::UTF8)
  Say ('STAGE5 conf_written bytes=' + (New-Object IO.FileInfo($confPath)).Length)
}

# ---------------- stage 6: tunnel reachability ----------------
$tc = $null
try { $tc = Test-NetConnection -ComputerName '127.0.0.1' -Port $TunnelPort -InformationLevel Quiet -WarningAction SilentlyContinue } catch { $tc = $null }
if (-not $tc) {
  Stop 'tunnel' ('127.0.0.1:' + $TunnelPort + ' closed -- start the PC side reverse tunnel first') 4
}
Say ('STAGE6 tunnel_open 127.0.0.1:' + $TunnelPort)

# ---------------- stage 7: prove PC trusts this box key (real listing) ----------------
$lsdOut = @(& $RcloneExe lsd $script:remotePath --timeout 45s --contimeout 15s --retries 1 2>&1)
$lsdRc = $LASTEXITCODE
if ($lsdRc -ne 0) {
  Say ('STAGE7 sftp_probe_failed rc=' + $lsdRc + ' out=' + (($lsdOut | Select-Object -First 3) -join ' | '))
  Stop 'trust' 'PC rejected this box key or path unreadable -- append the public key above to PC administrators_authorized_keys' 5
}
Say ('STAGE7 sftp_probe_ok entries=' + $lsdOut.Count)

# ---------------- stage 8: mount launcher + watchdog tasks ----------------
$pmount = Join-Path 'C:\mnt' 'pmount.ps1'
$watchdog = Join-Path 'C:\mnt' 'ecs_watchdog.ps1'
$mountArgs = 'mount ' + $script:remotePath + ' ' + $script:drive + ' --links --vfs-cache-mode full --vfs-cache-max-size 4G --cache-dir ' + $CacheDir + ' --volname PC_WebArch --dir-cache-time 10s --log-file ' + $LogFile + ' --sftp-idle-timeout 0 --low-level-retries 20'

$pmountBody = @'
# pmount.ps1 -- (re)start the rclone sftp mount. Generated by ta_onboard_new_ecs.ps1.
$ErrorActionPreference = 'Continue'
$log = 'C:\mnt\pmount.log'
function L([string]$m) { Add-Content -LiteralPath $log -Value ((Get-Date).ToString('s') + ' ' + $m) }
for ($i = 0; $i -lt 3; $i++) {
  $p = @(Get-CimInstance Win32_Process -Filter "Name='rclone.exe'" -ErrorAction SilentlyContinue |
    Where-Object { ([string]$_.CommandLine) -match '(\s|^)mount(\s|$)' })
  if ($p.Count -eq 0) { break }
  L ('killing stale rclone pid=' + ($p | ForEach-Object { $_.ProcessId } -join ','))
  $p | ForEach-Object { try { Stop-Process -Id $_.ProcessId -Force -ErrorAction Stop } catch { } }
  Start-Sleep -Seconds 3
}
$args = @(__MOUNT_ARGS__)
L 'starting rclone mount'
$pr = Start-Process -FilePath '__RCLONE__' -ArgumentList $args -WindowStyle Hidden -PassThru
L ('started pid=' + $pr.Id)
Start-Sleep -Seconds 8
$ok = @(Get-CimInstance Win32_LogicalDisk -ErrorAction SilentlyContinue | Where-Object { [string]$_.DeviceID -eq '__DRIVE__' -and [string]$_.VolumeName -eq 'PC_WebArch' })
L ('verify letter_present=' + ($ok.Count -gt 0))
if ($ok.Count -gt 0) {
  try { $n = @([IO.Directory]::GetFileSystemEntries('__ROOT__')).Count; L ('top_entries=' + $n) } catch { L 'list_failed' }
}
'@
$pmountBody = $pmountBody.Replace('__MOUNT_ARGS__', ($mountArgs -replace "'", "''").Replace($script:remotePath, $script:remotePath))
$pmountBody = $pmountBody.Replace('__RCLONE__', $RcloneExe).Replace('__DRIVE__', $script:drive).Replace('__ROOT__', $script:mountRoot)

$watchdogBody = @'
# ecs_watchdog.ps1 -- keep the rclone mount alive. Generated by ta_onboard_new_ecs.ps1.
$ErrorActionPreference = 'Continue'
$log = 'C:\mnt\watchdog.log'
function L([string]$m) { Add-Content -LiteralPath $log -Value ((Get-Date).ToString('s') + ' ' + $m) }
$proc = @(Get-CimInstance Win32_Process -Filter "Name='rclone.exe'" -ErrorAction SilentlyContinue |
  Where-Object { ([string]$_.CommandLine) -match '(\s|^)mount(\s|$)' })
$vol = @(Get-CimInstance Win32_LogicalDisk -ErrorAction SilentlyContinue |
  Where-Object { [string]$_.DeviceID -eq '__DRIVE__' -and [string]$_.VolumeName -eq 'PC_WebArch' })
if ($proc.Count -ge 1 -and $vol.Count -ge 1) { exit 0 }
L ('degraded procs=' + $proc.Count + ' volume=' + $vol.Count + ' -> remount')
& powershell.exe -NoProfile -ExecutionPolicy Bypass -File 'C:\mnt\pmount.ps1' | Out-Null
exit 1
'@
$watchdogBody = $watchdogBody.Replace('__DRIVE__', $script:drive)

if ($script:dry) {
  Say ('STAGE8 would_write ' + $pmount + ' and ' + $watchdog)
} else {
  [IO.File]::WriteAllText($pmount, $pmountBody, [Text.Encoding]::ASCII)
  [IO.File]::WriteAllText($watchdog, $watchdogBody, [Text.Encoding]::ASCII)
  Say ('STAGE8 scripts_written pmount=' + (New-Object IO.FileInfo($pmount)).Length + 'B watchdog=' + (New-Object IO.FileInfo($watchdog)).Length + 'B')
}

if (-not $SkipTask) {
  if ($script:dry) { Say 'STAGE8 would_register RclonePMount + EcsMountWatchdog' }
  else {
    $tr1 = 'powershell.exe -NoProfile -ExecutionPolicy Bypass -File ' + $pmount
    $tr2 = 'powershell.exe -NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File ' + $watchdog
    [void](& schtasks.exe /Create /TN 'RclonePMount' /TR $tr1 /SC ONSTART /RU SYSTEM /RL HIGHEST /F 2>&1)
    $rc1 = $LASTEXITCODE
    [void](& schtasks.exe /Create /TN 'EcsMountWatchdog' /TR $tr2 /SC MINUTE /MO 5 /RU SYSTEM /RL HIGHEST /F 2>&1)
    $rc2 = $LASTEXITCODE
    Say ('STAGE8 task_register RclonePMount=' + $rc1 + ' EcsMountWatchdog=' + $rc2)
    if ($rc1 -ne 0 -or $rc2 -ne 0) { Stop 'task' 'schtasks_create_failed' 6 }
    [void](& schtasks.exe /Run /TN 'RclonePMount' 2>&1)
    Start-Sleep -Seconds 12
  }
}

# ---------------- stage 9: mount proof ----------------
$proof = @(Get-CimInstance Win32_LogicalDisk -ErrorAction SilentlyContinue | Where-Object { [string]$_.DeviceID -eq $script:drive -and [string]$_.VolumeName -eq 'PC_WebArch' })
if ($proof.Count -eq 0) {
  Stop 'mount' ('letter ' + $script:drive + ' has no PC_WebArch volume -- see ' + $LogFile) 3
}
Say ('STAGE9 volume_ok ' + $script:drive + ' size_gb=' + [math]::Round($proof[0].Size / 1GB, 1))
$topCount = -1
try { $topCount = @([IO.Directory]::GetFileSystemEntries($script:mountRoot)).Count } catch { $topCount = -1 }
Say ('STAGE9 top_entries=' + $topCount)
if ($topCount -lt 1) { Stop 'mount' 'mount_empty_or_unreadable' 3 }

Say ('RESULT=OK next=run ta_bootstrap_ecs.ps1 -SourceRoot ' + $script:mountRoot)
exit 0

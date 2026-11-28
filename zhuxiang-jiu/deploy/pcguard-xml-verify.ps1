# pcguard-xml-verify.ps1 -- READ-ONLY readback comparison of the PC task
# \EcsTunnelGuard against the registered S5-PCGUARD-P1 XML (2026-11-20,
# archive pcguard-p1.txt lines 22-61). Gap (3) deliverable, 2026-11-21.
# Runs ON THE PC (DESKTOP-6DK69FI) in an ELEVATED PowerShell. It never
# modifies the task, never touches ecstunnel.ps1, sshd_config, keys, or
# the R4/D28 preserved faces. Only local writes: archive under
# C:\ProgramData\ecstunnel\verify\ (XML snapshot + result report) so the
# operator can return them to the repo side.
# Exact command for the PC operator (elevated):
#   powershell -NoProfile -ExecutionPolicy Bypass -File <this file>
# <this file> = repo zhuxiang-jiu\deploy\pcguard-xml-verify.ps1 (on the PC
# D: workspace) or a local copy. Exit 0=PASS 1=FAIL (fail-closed).
# Expected values below are verbatim from the P1 registration archive.
$ErrorActionPreference = 'Stop'
$ts = Get-Date -Format 'yyyyMMddHHmmss'
$vdir = 'C:\ProgramData\ecstunnel\verify'
if (-not [IO.Directory]::Exists($vdir)) { [void][IO.Directory]::CreateDirectory($vdir) }
$report = Join-Path $vdir "pcguard-verify-$ts.txt"
$xmlPath = Join-Path $vdir "pcguard-xml-$ts.xml"
$lines = New-Object Collections.Generic.List[string]
function L([string]$s) { $lines.Add($s); Write-Output $s }
$fail = 0
function Ck([string]$name, [bool]$ok, [string]$got) {
  if ($ok) { L "PASS $name" } else { $script:fail++; L "FAIL $name got=$got" }
}
L "pcguard-xml-verify ts=$ts host=$env:COMPUTERNAME"
$elev = ([Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
Ck 'G0 elevated' $elev ([string]$elev)
if (-not $elev) { L 'RESULT FAIL (not elevated; rerun as administrator)'; [IO.File]::WriteAllLines($report, $lines); exit 1 }
$task = Get-ScheduledTask -TaskName 'EcsTunnelGuard' -ErrorAction SilentlyContinue
if ($null -eq $task) { L 'FAIL task EcsTunnelGuard ABSENT'; L 'RESULT FAIL'; [IO.File]::WriteAllLines($report, $lines); exit 1 }
L "task state=$($task.State) (expected Running)"
$raw = Export-ScheduledTask -TaskName 'EcsTunnelGuard'
[IO.File]::WriteAllText($xmlPath, $raw, [Text.Encoding]::Unicode)
L "xml archived: $xmlPath"
$x = [xml]$raw
# --- registration info ---
Ck 'xml version=1.4' ($x.Task.version -eq '1.4') ([string]$x.Task.version)
$expDesc = 'S5 PC tunnel guardian (design 3.6): one process, three reverse tunnels.'
Ck 'Description verbatim' ($x.Task.RegistrationInfo.Description -eq $expDesc) ([string]$x.Task.RegistrationInfo.Description)
Ck 'URI=\EcsTunnelGuard' ($x.Task.RegistrationInfo.URI -eq '\EcsTunnelGuard') ([string]$x.Task.RegistrationInfo.URI)
# --- principal (XML + live object) ---
Ck 'Principal UserId=S-1-5-18' ($x.Task.Principals.Principal.UserId -eq 'S-1-5-18') ([string]$x.Task.Principals.Principal.UserId)
Ck 'Principal RunLevel=HighestAvailable' ($x.Task.Principals.Principal.RunLevel -eq 'HighestAvailable') ([string]$x.Task.Principals.Principal.RunLevel)
Ck 'Principal LogonType=ServiceAccount (live)' ([string]$task.Principal.LogonType -eq 'ServiceAccount') ([string]$task.Principal.LogonType)
Ck 'Principal RunLevel=Highest (live)' ([string]$task.Principal.RunLevel -eq 'Highest') ([string]$task.Principal.RunLevel)
# --- settings (XML verbatim) ---
$s = $x.Task.Settings
Ck 'DisallowStartIfOnBatteries=false' ($s.DisallowStartIfOnBatteries -eq 'false') ([string]$s.DisallowStartIfOnBatteries)
Ck 'StopIfGoingOnBatteries=false' ($s.StopIfGoingOnBatteries -eq 'false') ([string]$s.StopIfGoingOnBatteries)
Ck 'ExecutionTimeLimit=PT0S' ($s.ExecutionTimeLimit -eq 'PT0S') ([string]$s.ExecutionTimeLimit)
Ck 'Hidden=true' ($s.Hidden -eq 'true') ([string]$s.Hidden)
Ck 'MultipleInstancesPolicy=IgnoreNew' ($s.MultipleInstancesPolicy -eq 'IgnoreNew') ([string]$s.MultipleInstancesPolicy)
Ck 'RestartOnFailure Count=999' ($s.RestartOnFailure.Count -eq '999') ([string]$s.RestartOnFailure.Count)
Ck 'RestartOnFailure Interval=PT1M' ($s.RestartOnFailure.Interval -eq 'PT1M') ([string]$s.RestartOnFailure.Interval)
Ck 'StartWhenAvailable=true' ($s.StartWhenAvailable -eq 'true') ([string]$s.StartWhenAvailable)
Ck 'IdleSettings StopOnIdleEnd=false' ($s.IdleSettings.StopOnIdleEnd -eq 'false') ([string]$s.IdleSettings.StopOnIdleEnd)
Ck 'IdleSettings RestartOnIdle=false' ($s.IdleSettings.RestartOnIdle -eq 'false') ([string]$s.IdleSettings.RestartOnIdle)
Ck 'UseUnifiedSchedulingEngine=true' ($s.UseUnifiedSchedulingEngine -eq 'true') ([string]$s.UseUnifiedSchedulingEngine)
# --- triggers: exactly one BootTrigger, no Repetition ---
$tn = @($x.Task.Triggers.ChildNodes | Where-Object { $_.NodeType -eq 'Element' })
Ck 'single trigger' ($tn.Count -eq 1) ("count=$($tn.Count)")
Ck 'trigger is BootTrigger' (($tn.Count -ge 1) -and ($tn[0].LocalName -eq 'BootTrigger')) ($(if ($tn.Count -ge 1) { $tn[0].LocalName } else { 'none' }))
Ck 'no Repetition anywhere in XML' ($raw -notmatch '<Repetition') 'present'
# --- actions: single Exec, verbatim command line ---
$an = @($x.Task.Actions.ChildNodes | Where-Object { $_.NodeType -eq 'Element' })
Ck 'single action' ($an.Count -eq 1) ("count=$($an.Count)")
$exec = $x.Task.Actions.Exec
$expCmd = 'C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe'
$expArg = '-NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File C:\ProgramData\ecstunnel\ecstunnel.ps1'
$expWd = 'C:\ProgramData\ecstunnel'
Ck 'Exec Command verbatim' ($exec.Command -eq $expCmd) ([string]$exec.Command)
Ck 'Exec Arguments verbatim' ($exec.Arguments -eq $expArg) ([string]$exec.Arguments)
Ck 'Exec WorkingDirectory verbatim' ($exec.WorkingDirectory -eq $expWd) ([string]$exec.WorkingDirectory)
# --- guardian script baseline (gap (1) registered sha16) ---
$gs = 'C:\ProgramData\ecstunnel\ecstunnel.ps1'
$gOk = $false; $gSha = 'ABSENT'; $gBytes = -1
if ([IO.File]::Exists($gs)) {
  $fs = [IO.File]::Open($gs, 'Open', 'Read', 'ReadWrite')
  try {
    $sha = [Security.Cryptography.SHA256]::Create()
    $gSha = ([BitConverter]::ToString($sha.ComputeHash($fs)) -replace '-', '').Substring(0, 16).ToLower()
    $gBytes = $fs.Length
  } finally { $fs.Close() }
  $gOk = ($gSha -eq 'b336f59622fa1689' -and $gBytes -eq 7959)
}
Ck 'ecstunnel.ps1 bytes=7959 sha16=b336f59622fa1689' $gOk ("bytes=$gBytes sha16=$gSha")
# --- verdict ---
if ($fail -eq 0) { L 'RESULT PASS (all fields match P1 registration)' } else { L "RESULT FAIL ($fail field(s) mismatched)" }
L "report archived: $report"
[IO.File]::WriteAllLines($report, $lines)
L 'RETURN-DELIVERY: send both archived files back to the repo side (deploy/tmp/) for registration.'
if ($fail -eq 0) { exit 0 } else { exit 1 }

# rustdesk-server-newbox-deploy.ps1
# One-shot deploy of the self-hosted RustDesk ID server (hbbs) and relay server (hbbr)
# on the NEW ECS box (8.141.4.200). Run ON THE BOX ITSELF, over RDP, elevated.
#
# Context: the old box 39.107.43.149 (hbbs/hbbr without key check) is being retired.
# This deploys hbbs/hbbr on the new box WITH KEY CHECK ENFORCED (hbbs -k _ / hbbr -k _):
# a client whose "Key" field does not equal the server public key is rejected with
# LICENSE_MISMATCH at register / punch-hole / request-relay time (rustdesk-server
# 1.1.16, src/rendezvous_server.rs get_server_sk + punch_hole check).
#
# Binaries: GitHub release rustdesk/rustdesk-server tag 1.1.16, asset
#   rustdesk-server-windows-x86_64-unsigned.zip. The zip is taken, in this order, from
#     1. -ZipPath <file>,
#     2. the folder this script sits in (copy both files there first),
#     3. a direct download from the GitHub release (last resort, can be slow).
#   The SHA256 below is pinned (it is the "digest" field GitHub publishes for this
#   asset): another or truncated zip is refused.
#
# Usage (on the box, e.g. after copying this script and the zip into C:\rds):
#   powershell -NoProfile -ExecutionPolicy Bypass -File "C:\rds\rustdesk-server-newbox-deploy.ps1"
# Optional switches: -ServerIp <ip>  -ZipPath <zip file>  -ZipSha256 <hex>
#
# Steps (idempotent, safe to re-run):
#   1. self-elevates; refuses when a task named RustDeskServer exists (that is the OLD
#      box layout) or when a foreign hbbs/hbbr process or listener already owns the ports;
#   2. verifies the zip and installs hbbs.exe / hbbr.exe into C:\ProgramData\rustdesk-server\;
#   3. adds Windows Firewall inbound rules (TCP 21115-21119, UDP 21116);
#   4. registers two boot-start tasks (SYSTEM, ExecutionTimeLimit PT0S, restart 999 x 1 min,
#      IgnoreNew, no repetition trigger):
#         RustDeskServerHbbs  ->  hbbs.exe -r <ServerIp> -k _   (starts at boot)
#         RustDeskServerHbbr  ->  hbbr.exe -k _                 (starts 30 s after boot,
#                               so hbbs has written the key pair first)
#      stdout/stderr of both go to hbbs.out.log / hbbr.out.log in the install directory;
#   5. starts hbbs, waits for the key pair, starts hbbr, waits for the listeners, then
#      copies the PUBLIC key (id_ed25519.pub) to the desktop as
#      rustdesk-newbox-public-key.txt, so it can be taken back over the RDP clipboard.
#      The PRIVATE key id_ed25519 stays in the install directory and is never copied.
#
# Never touched: \EcsMount, \EcsSweep, \EcsRegressionPatrol, C:\mnt, sshd_config, the
# PC workspace mount and its rclone processes, and every other scheduled task or
# process on this box. ASCII only.

#requires -Version 5.1
param(
    [string]$ServerIp = '8.141.4.200',
    [string]$ZipPath = '',
    [string]$ZipSha256 = 'b865a3a62fc8755b45480c508f1c4871c3338590408dda8c58c7e9c373b7adb0'
)

$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'

# A relative -ZipPath is resolved now (before the elevated relaunch changes nothing
# but the working directory might) and handed on as an absolute path.
if ($ZipPath) {
    if (-not [IO.Path]::IsPathRooted($ZipPath)) {
        $ZipPath = $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($ZipPath)
    }
    if ($PSBoundParameters.ContainsKey('ZipPath')) { $PSBoundParameters['ZipPath'] = $ZipPath }
}

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------
$inst       = 'C:\ProgramData\rustdesk-server'
$backupDir  = Join-Path $inst 'backup'
$hbbsExe    = Join-Path $inst 'hbbs.exe'
$hbbrExe    = Join-Path $inst 'hbbr.exe'
$pubKey     = Join-Path $inst 'id_ed25519.pub'
$hbbsLog    = Join-Path $inst 'hbbs.out.log'
$hbbrLog    = Join-Path $inst 'hbbr.out.log'
$deployLog  = Join-Path $inst 'deploy.log'
$taskHbbs   = 'RustDeskServerHbbs'
$taskHbbr   = 'RustDeskServerHbbr'
$oldBoxTask = 'RustDeskServer'
$stamp      = Get-Date -Format 'yyyyMMdd-HHmmss'

$zipName = 'rustdesk-server-windows-x86_64-unsigned.zip'
$zipUrl  = 'https://github.com/rustdesk/rustdesk-server/releases/download/1.1.16/' + $zipName
$desktopKeyName = 'rustdesk-newbox-public-key.txt'

$tcpPorts = @(21115, 21116, 21117)
$script:workDir = $null

function Say([string]$m) {
    $line = (Get-Date -Format 'yyyy-MM-dd HH:mm:ss') + ' ' + $m
    Write-Host $line
    try { Add-Content -Path $deployLog -Value $line -Encoding UTF8 } catch { }
}

function Close-Window {
    if ($Host.Name -eq 'ConsoleHost') { Read-Host 'Press Enter to close' | Out-Null }
}

function Fail([string]$m) {
    Say ('ERROR: ' + $m)
    Say 'RESULT: FAILED'
    if ($script:workDir -and [IO.Directory]::Exists($script:workDir)) {
        Remove-Item $script:workDir -Recurse -Force -ErrorAction SilentlyContinue
    }
    Close-Window
    exit 1
}

function Get-TcpListeners {
    return @(Get-NetTCPConnection -State Listen -ErrorAction SilentlyContinue |
        Where-Object { $tcpPorts -contains $_.LocalPort } | ForEach-Object { $_.LocalPort } | Sort-Object -Unique)
}

# hbbs logs its public key ("Key: ...") at startup: mask that line in console/log
# tails, so the output can be pasted or shared without carrying the key around.
function Get-LogTail([string]$path) {
    return @(Get-Content $path -Tail 15 -ErrorAction SilentlyContinue |
        ForEach-Object { $_ -replace '(?i)(Key:\s*)\S+', '$1<masked>' })
}

# Locate the release zip: -ZipPath, then next to this script, then GitHub download.
function Find-Zip([string]$downloadDir) {
    if ($ZipPath) {
        if (-not [IO.File]::Exists($ZipPath)) {
            Fail ('-ZipPath was given but the file does not exist: ' + $ZipPath + '. Nothing was installed.')
        }
        Say ('Using the zip given with -ZipPath: ' + $ZipPath)
        return $ZipPath
    }
    $beside = Join-Path $PSScriptRoot $zipName
    if ([IO.File]::Exists($beside)) {
        Say ('Using the zip next to this script: ' + $beside)
        return $beside
    }
    $target = Join-Path $downloadDir $zipName
    Say ('No zip next to this script; downloading it from GitHub (this can take a while): ' + $zipUrl)
    try {
        [Net.ServicePointManager]::SecurityProtocol = [Net.ServicePointManager]::SecurityProtocol -bor [Net.SecurityProtocolType]::Tls12
        Invoke-WebRequest -Uri $zipUrl -OutFile $target -UseBasicParsing
    } catch {
        Fail ('Download failed (' + $_.Exception.GetType().Name + '). Copy ' + $zipName +
            ' into the same folder as this script and run again. Nothing was installed.')
    }
    if (-not [IO.File]::Exists($target)) {
        Fail ('Download produced no file. Copy ' + $zipName + ' into the same folder as this script and run again. Nothing was installed.')
    }
    return $target
}

# cmd /c wrapper so the server's stdout/stderr land in a file. hbbs/hbbr write and read
# id_ed25519[.pub] relative to the working directory, hence -WorkingDirectory.
function Ensure-Task([string]$name, [string]$exe, [string]$exeArgs, [string]$log, [string]$bootDelay) {
    $existing = Get-ScheduledTask -TaskName $name -ErrorAction SilentlyContinue
    if ($existing) {
        $argNow = [string]$existing.Actions[0].Arguments
        if ([string]$existing.Actions[0].Execute -ne 'C:\Windows\System32\cmd.exe' -or -not $argNow.Contains($inst)) {
            Fail ('Task ' + $name + ' exists but was not created by this script; refusing to replace it.')
        }
        New-Item -ItemType Directory -Path $backupDir -Force | Out-Null
        $bk = Join-Path $backupDir ($name + '.' + $stamp + '.xml')
        Export-ScheduledTask -TaskName $name | Out-File -FilePath $bk -Encoding ASCII
        Say ('Previous definition of task ' + $name + ' backed up to ' + $bk)
        Unregister-ScheduledTask -TaskName $name -Confirm:$false
    }
    $argLine  = '/c ""' + $exe + '" ' + $exeArgs + ' >>"' + $log + '" 2>&1"'
    $action   = New-ScheduledTaskAction -Execute 'C:\Windows\System32\cmd.exe' -Argument $argLine -WorkingDirectory $inst
    $trigger  = New-ScheduledTaskTrigger -AtStartup
    $trigger.Delay = $bootDelay
    $settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -StartWhenAvailable `
        -RestartCount 999 -RestartInterval (New-TimeSpan -Minutes 1) -MultipleInstances IgnoreNew
    Register-ScheduledTask -TaskName $name -Action $action -Trigger $trigger -Settings $settings -User 'SYSTEM' -RunLevel Highest | Out-Null
    # PS 5.1 rejects a zero ExecutionTimeLimit in New-ScheduledTaskSettingsSet; set the
    # CIM string afterwards (PT0S = no 72 h kill), then read everything back.
    $t = Get-ScheduledTask -TaskName $name
    $t.Settings.ExecutionTimeLimit = 'PT0S'
    Set-ScheduledTask -TaskName $name -Settings $t.Settings | Out-Null
    $chk = Get-ScheduledTask -TaskName $name
    $ok = ([string]$chk.Settings.ExecutionTimeLimit -eq 'PT0S') -and ([string]$chk.Settings.MultipleInstances -eq 'IgnoreNew') -and
        ([string]$chk.Settings.RestartCount -eq '999') -and ([string]$chk.Settings.RestartInterval -eq 'PT1M') -and
        ([string]$chk.Principal.UserId -eq 'SYSTEM') -and (@($chk.Triggers).Count -eq 1) -and
        ($chk.Triggers[0].CimClass.CimClassName -eq 'MSFT_TaskBootTrigger') -and ([string]$chk.Triggers[0].Delay -eq $bootDelay)
    if (-not $ok) { Fail ('Task ' + $name + ' was registered but its settings did not read back as expected. Stopping before start.') }
    Say ('Task ' + $name + ' registered: SYSTEM, boot trigger (delay ' + $bootDelay + '), PT0S, restart 999 x 1 min, IgnoreNew.')
}

# ---------------------------------------------------------------------------
# 0. Elevation
# ---------------------------------------------------------------------------
$principal = New-Object Security.Principal.WindowsPrincipal([Security.Principal.WindowsIdentity]::GetCurrent())
if (-not $principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {
    Write-Host 'Administrator rights are required. Relaunching elevated (approve the UAC prompt)...'
    $relaunch = '-NoProfile -ExecutionPolicy Bypass -File "' + $PSCommandPath + '"'
    foreach ($k in $PSBoundParameters.Keys) { $relaunch += ' -' + $k + ' "' + [string]$PSBoundParameters[$k] + '"' }
    $proc = Start-Process -FilePath 'powershell.exe' -ArgumentList $relaunch -Verb RunAs -Wait -PassThru
    exit $proc.ExitCode
}

try {
    New-Item -ItemType Directory -Path $inst -Force | Out-Null
} catch { Write-Host ('ERROR: cannot create ' + $inst + ': ' + $_.Exception.Message); exit 1 }

Say ('=== rustdesk-server deploy start on ' + $env:COMPUTERNAME + ' (user ' + $env:USERNAME + ') ===')

try {
    # -----------------------------------------------------------------------
    # 1. Guards (fail closed)
    # -----------------------------------------------------------------------
    if (Get-ScheduledTask -TaskName $oldBoxTask -ErrorAction SilentlyContinue) {
        Fail ('A task named ' + $oldBoxTask + ' exists. That is the OLD box layout, which this script must not touch. Nothing was changed.')
    }

    $serverProcs = @(Get-CimInstance Win32_Process -Filter "Name='hbbs.exe' OR Name='hbbr.exe'")
    $foreign = @($serverProcs | Where-Object { -not $_.ExecutablePath -or -not $_.ExecutablePath.StartsWith($inst, [StringComparison]::OrdinalIgnoreCase) })
    if ($foreign.Count -gt 0) {
        Fail ('hbbs/hbbr is already running from outside ' + $inst + ' (pid ' + (($foreign | ForEach-Object { $_.ProcessId }) -join ',') + '). Nothing was changed.')
    }
    $ownPids = @($serverProcs | Where-Object { $_.ExecutablePath } | ForEach-Object { $_.ProcessId })

    $foreignListeners = @(Get-NetTCPConnection -State Listen -ErrorAction SilentlyContinue |
        Where-Object { $_.LocalPort -ge 21115 -and $_.LocalPort -le 21119 -and $ownPids -notcontains $_.OwningProcess })
    if ($foreignListeners.Count -gt 0) {
        Fail ('Another program already listens on a RustDesk server port: ' +
            (($foreignListeners | ForEach-Object { [string]$_.LocalPort + ' pid=' + [string]$_.OwningProcess }) -join ', ') + '. Nothing was changed.')
    }

    # -----------------------------------------------------------------------
    # 2. Already-deployed short cut: tasks running, listeners up, key present
    # -----------------------------------------------------------------------
    $ownTasks = @(($taskHbbs, $taskHbbr) | ForEach-Object { Get-ScheduledTask -TaskName $_ -ErrorAction SilentlyContinue })
    $listenTcp = Get-TcpListeners
    $listenUdp = @(Get-NetUDPEndpoint -LocalPort 21116 -ErrorAction SilentlyContinue)
    $missingTcp = @($tcpPorts | Where-Object { $listenTcp -notcontains $_ })
    $notRunning = @($ownTasks | Where-Object { $_.State -ne 'Running' })
    $already = ($ownTasks.Count -eq 2) -and ($notRunning.Count -eq 0) -and ($missingTcp.Count -eq 0) -and
        ($listenUdp.Count -gt 0) -and [IO.File]::Exists($pubKey)

    if ($already) {
        Say 'Already deployed: both tasks running, listeners up, key present. Skipping install.'
    } else {
        # -------------------------------------------------------------------
        # 3. Release zip -> SHA256-verified -> installed
        # -------------------------------------------------------------------
        $work = Join-Path $env:TEMP ('rds-deploy-' + [Guid]::NewGuid().ToString('N'))
        $script:workDir = $work
        New-Item -ItemType Directory -Path $work -Force | Out-Null

        $zipLocal = Find-Zip $work
        $sha = (Get-FileHash -Path $zipLocal -Algorithm SHA256).Hash.ToLowerInvariant()
        if ($sha -ne $ZipSha256.ToLowerInvariant()) {
            Fail ('Release zip SHA256 mismatch. Expected ' + $ZipSha256.ToLowerInvariant() + ' but got ' + $sha + '. Nothing was installed.')
        }
        Say ('zip SHA256 verified: ' + $sha)

        $xdir = Join-Path $work 'x'
        New-Item -ItemType Directory -Path $xdir -Force | Out-Null
        Add-Type -AssemblyName System.IO.Compression.FileSystem
        [IO.Compression.ZipFile]::ExtractToDirectory($zipLocal, $xdir)
        $hbbsSrc = Get-ChildItem -Path $xdir -Recurse -Filter 'hbbs.exe' | Select-Object -First 1
        $hbbrSrc = Get-ChildItem -Path $xdir -Recurse -Filter 'hbbr.exe' | Select-Object -First 1
        if (-not $hbbsSrc -or -not $hbbrSrc) { Fail 'The zip does not contain hbbs.exe and hbbr.exe. Nothing was installed.' }

        foreach ($t in @($taskHbbs, $taskHbbr)) { Stop-ScheduledTask -TaskName $t -ErrorAction SilentlyContinue }
        foreach ($procId in $ownPids) { Stop-Process -Id $procId -Force -ErrorAction SilentlyContinue }
        Start-Sleep -Seconds 1

        # The install directory holds the server private key: SYSTEM + Administrators only.
        & icacls.exe $inst /inheritance:r /grant:r '*S-1-5-18:(OI)(CI)F' '*S-1-5-32-544:(OI)(CI)F' | Out-Null

        New-Item -ItemType Directory -Path $backupDir -Force | Out-Null
        foreach ($exe in @($hbbsExe, $hbbrExe)) {
            if ([IO.File]::Exists($exe)) { Copy-Item $exe (Join-Path $backupDir ((Split-Path $exe -Leaf) + '.' + $stamp)) -Force }
        }
        Copy-Item $hbbsSrc.FullName $hbbsExe -Force
        Copy-Item $hbbrSrc.FullName $hbbrExe -Force
        Say ('Installed hbbs.exe (' + (Get-Item $hbbsExe).Length + ' bytes) and hbbr.exe (' + (Get-Item $hbbrExe).Length + ' bytes) in ' + $inst + '; replaced binaries, if any, are in ' + $backupDir)
        Remove-Item $work -Recurse -Force
        $script:workDir = $null

        # -------------------------------------------------------------------
        # 4. Firewall (a means, not the goal: a failure is reported, and
        #    reachability is verified from the PC afterwards)
        # -------------------------------------------------------------------
        try {
            $fwTcp = 'RustDesk Server (hbbs/hbbr) TCP-in 21115-21119'
            $fwUdp = 'RustDesk Server (hbbs/hbbr) UDP-in 21116'
            if (-not (Get-NetFirewallRule -DisplayName $fwTcp -ErrorAction SilentlyContinue)) {
                New-NetFirewallRule -DisplayName $fwTcp -Direction Inbound -Protocol TCP -LocalPort 21115, 21116, 21117, 21118, 21119 -Action Allow -Profile Any | Out-Null
            }
            if (-not (Get-NetFirewallRule -DisplayName $fwUdp -ErrorAction SilentlyContinue)) {
                New-NetFirewallRule -DisplayName $fwUdp -Direction Inbound -Protocol UDP -LocalPort 21116 -Action Allow -Profile Any | Out-Null
            }
            Say 'Firewall inbound rules present: TCP 21115-21119, UDP 21116.'
        } catch {
            Say ('WARNING: could not create the firewall rules (' + $_.Exception.Message + '). If the Windows firewall is on, the ports may stay blocked; verify reachability from the PC.')
        }

        # -------------------------------------------------------------------
        # 5. Scheduled tasks, then hbbs first (it creates the key pair), then hbbr
        # -------------------------------------------------------------------
        Ensure-Task $taskHbbs $hbbsExe ('-r ' + $ServerIp + ' -k _') $hbbsLog 'PT0S'
        Ensure-Task $taskHbbr $hbbrExe '-k _' $hbbrLog 'PT30S'

        Start-ScheduledTask -TaskName $taskHbbs
        $deadline = (Get-Date).AddSeconds(30)
        while (-not [IO.File]::Exists($pubKey) -and (Get-Date) -lt $deadline) { Start-Sleep -Seconds 2 }
        if (-not [IO.File]::Exists($pubKey)) {
            if ([IO.File]::Exists($hbbsLog)) { Get-LogTail $hbbsLog | ForEach-Object { Say ('    hbbs: ' + $_) } }
            Fail 'hbbs did not create the key pair in time. The tasks stay registered; re-run after fixing the cause.'
        }
        Start-ScheduledTask -TaskName $taskHbbr
        Say 'hbbs started and wrote the key pair; hbbr started.'

        # -------------------------------------------------------------------
        # 6. Wait for listeners
        # -------------------------------------------------------------------
        $deadline = (Get-Date).AddSeconds(45)
        do {
            Start-Sleep -Seconds 3
            $listenTcp = Get-TcpListeners
            $listenUdp = @(Get-NetUDPEndpoint -LocalPort 21116 -ErrorAction SilentlyContinue)
            $missingTcp = @($tcpPorts | Where-Object { $listenTcp -notcontains $_ })
        } until (($missingTcp.Count -eq 0 -and $listenUdp.Count -gt 0) -or (Get-Date) -gt $deadline)

        $states = @(($taskHbbs, $taskHbbr) | ForEach-Object { $_ + '=' + [string](Get-ScheduledTask -TaskName $_).State })
        Say ('Task states: ' + ($states -join ', '))
        Say ('TCP listeners: ' + ($listenTcp -join ',') + '   UDP 21116 endpoints: ' + $listenUdp.Count)
        if ($missingTcp.Count -gt 0 -or $listenUdp.Count -eq 0) {
            foreach ($lg in @($hbbsLog, $hbbrLog)) {
                if ([IO.File]::Exists($lg)) { Say ('--- tail of ' + $lg + ' ---'); Get-LogTail $lg | ForEach-Object { Say ('    ' + $_) } }
            }
            Fail 'The servers did not come up as expected (see log tails above). They are left registered; re-run after fixing the cause.'
        }
        Say ('Server public key file: ' + $pubKey + ' (' + (Get-Item $pubKey).Length + ' bytes)')
    }

    # -----------------------------------------------------------------------
    # 7. Put the PUBLIC key on the desktop for the trip back over the RDP clipboard
    # -----------------------------------------------------------------------
    $pubText = [IO.File]::ReadAllText($pubKey).Trim()
    if ($pubText.Length -lt 32 -or $pubText -notmatch '^[A-Za-z0-9+/=]+$') {
        Fail ('The public key file ' + $pubKey + ' looks malformed; it was not copied anywhere.')
    }
    $desktopKey = Join-Path ([Environment]::GetFolderPath('Desktop')) $desktopKeyName
    Copy-Item $pubKey $desktopKey -Force
    if (-not [IO.File]::Exists($desktopKey)) { Fail ('Could not copy the public key to the desktop (' + $desktopKey + '). It is still in ' + $pubKey) }
    Say ('Public key copy for the clients: ' + $desktopKey)
    Say 'The private key id_ed25519 stays in the install directory and is never copied.'

    Say 'RESULT: OK'
    Say ('Next (PC side): point the clients at ID server ' + $ServerIp + ', relay ' + $ServerIp + ', Key = the content of ' + $desktopKeyName)
} catch {
    Say ('ERROR: ' + $_.Exception.Message)
    Say ('At: ' + $_.InvocationInfo.PositionMessage)
    Say 'RESULT: FAILED'
    if ($script:workDir -and [IO.Directory]::Exists($script:workDir)) {
        Remove-Item $script:workDir -Recurse -Force -ErrorAction SilentlyContinue
    }
    Close-Window
    exit 1
}
Close-Window
exit 0

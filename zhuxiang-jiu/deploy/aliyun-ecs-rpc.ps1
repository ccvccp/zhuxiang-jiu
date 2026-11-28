# Aliyun ECS RPC helper: find instance / query cloud-assistant invocation result
# Usage:
#   powershell -File aliyun-ecs-rpc.ps1 FindInstance -Ip 8.147.66.237
#   powershell -File aliyun-ecs-rpc.ps1 Invoke -InvokeId t-xxxx
param(
    [Parameter(Position=0)][string]$Mode = 'Invoke',
    [string]$Ip = '8.147.66.237',
    [string]$InvokeId = '',
    [string]$RegionId = '',
    [string]$CommandFile = '',
    # LOAD-BEARING DEFAULT -- do not blank it: patrol-single.ps1 calls Send without -InstanceId
    # and depends on this value. The trade-off is that an instance-scoped read which forgets
    # -InstanceId silently resolves to this box, so SGQuery / InstVpc / SGJoin all print the id
    # they resolved. Read that id before trusting any of their output.
    [string]$InstanceId = 'i-0jl2lh29xbe4d0sownat',
    [int]$TimeoutSec = 3600,
    [string]$CommandName = 'cmd',
    [string]$SecurityGroupId = '',
    [string]$IpProtocol = 'tcp',
    [string]$PortRange = '3389/3389',
    [string]$SourceCidrIp = '',
    [string]$NicType = 'intranet',
    [string]$Priority = '1',
    # --- SGCreate / SGJoin / InstVpc (added 2026-11-18, step 3 of the third-box mount) ---
    [string]$VpcId = '',
    [string]$SecurityGroupName = '',
    # --- SendFile / FileStatus (added for zysec1rot1, see the SendFile branch) ---
    # Overwrite and ContentType are STRINGS, not bools: the signature canonicalises the raw
    # value, and a PowerShell $true stringifies to 'True'. Aliyun wants lowercase 'true'.
    [string]$TargetDir = '',
    [string]$FileName = '',
    [string]$ContentType = 'Base64',
    [string]$Overwrite = 'true',
    [string]$FileMode = ''
)

# credentials via env (never hardcode): set ALIYUN_AK_ID / ALIYUN_AK_SECRET before running
$script:AK = $env:ALIYUN_AK_ID
$script:SK = $env:ALIYUN_AK_SECRET
if (-not $script:AK -or -not $script:SK) { throw 'set $env:ALIYUN_AK_ID / $env:ALIYUN_AK_SECRET first' }

function ConvertTo-Pct([string]$s) {
    # PS5.1/.NET Framework EscapeDataString leaves RFC2396 mark chars !*'() unescaped;
    # Aliyun POP signature requires RFC3986 unreserved set only (A-Za-z0-9-_.~)
    return [Uri]::EscapeDataString($s).Replace('+','%20').Replace('*','%2A').Replace('%7E','~').Replace('!','%21').Replace("'","%27").Replace('(','%28').Replace(')','%29')
}

function Invoke-Rpc([hashtable]$params, [string]$version = '2014-05-26', [string]$method = 'GET') {
    $region = $params['RegionId']
    $hostEp = if ($region -and $region -ne 'cn-hangzhou') { "ecs.$region.aliyuncs.com" } else { 'ecs.aliyuncs.com' }
    $p = @{
        AccessKeyId      = $script:AK
        Action           = $params['Action']
        Format           = 'JSON'
        Version          = $version
        SignatureMethod  = 'HMAC-SHA1'
        SignatureVersion = '1.0'
        SignatureNonce   = [Guid]::NewGuid().ToString('N')
        Timestamp        = (Get-Date).ToUniversalTime().ToString('yyyy-MM-ddTHH:mm:ssZ')
    }
    foreach ($k in $params.Keys) { if ($k -ne 'Action') { $p[$k] = $params[$k] } }

    $sorted = $p.GetEnumerator() | Sort-Object Key
    $canon = ($sorted | ForEach-Object { "$(ConvertTo-Pct $_.Key)=$(ConvertTo-Pct ([string]$_.Value))" }) -join '&'
    $verb = $method.ToUpper()
    $sts = "$verb&$(ConvertTo-Pct '/')&$(ConvertTo-Pct $canon)"

    $hmac = New-Object System.Security.Cryptography.HMACSHA1
    $hmac.Key = [Text.Encoding]::UTF8.GetBytes($script:SK + '&')
    $sig = [Convert]::ToBase64String($hmac.ComputeHash([Text.Encoding]::UTF8.GetBytes($sts)))

    # RunCommand payloads are ~13KB, past the comfort zone of an HTTP request line, so
    # Send posts them as a form body instead of a querystring.
    # NOTE: the earlier IncompleteSignature failures were NOT a GET-vs-POST problem --
    # they were ConvertTo-Pct leaving ! ' ( ) * literal, so our canonical query differed
    # from the server's while the server still decoded CommandContent correctly. Fixed in
    # ConvertTo-Pct; pcttest.ps1 asserts it against a byte-exact RFC3986 encoder.
    # FAIL CLOSED. A WebException here (403 Forbidden.AccessKeyDisabled, throttling, DNS, timeout)
    # used to fall through with $resp still null: ConvertFrom-Json then threw, the caller indexed a
    # null array, and SGQuery finally printed "instance not found" -- an authentication failure
    # dressed up as a lookup miss. Surface the real reason and stop.
    # security-hard-coded.md force item 3.
    try {
        if ($verb -eq 'POST') {
            $resp = Invoke-WebRequest "https://$hostEp/" -Method Post -UseBasicParsing -TimeoutSec 60 `
                -ContentType 'application/x-www-form-urlencoded' `
                -Body "$canon&Signature=$(ConvertTo-Pct $sig)"
        } else {
            $resp = Invoke-WebRequest "https://$hostEp/?$canon&Signature=$(ConvertTo-Pct $sig)" -UseBasicParsing -TimeoutSec 30
        }
    } catch {
        $rec = $_
        $e = $rec.Exception
        # PS 5.1 puts the HTTP error body in ErrorDetails.Message -- that is where Aliyun's
        # Code / Message / RequestId JSON lives. The response stream is the fallback.
        $body = [string]$rec.ErrorDetails.Message
        $status = ''
        if ($e -and $e.Response) {
            try { $status = [int]$e.Response.StatusCode } catch { $status = '' }
            if (-not $body) {
                try {
                    $rs = $e.Response.GetResponseStream()
                    $body = (New-Object System.IO.StreamReader($rs, [Text.Encoding]::UTF8)).ReadToEnd()
                } catch { $body = '' }
            }
        }
        if ($body.Length -gt 500) { $body = $body.Substring(0, 500) }
        # Never echo the signed URL or the exception text verbatim: both can carry
        # AccessKeyId and Signature. Redact before the message leaves this function.
        $why = ([string]$e.Message).Replace($script:AK, '<AK-REDACTED>').Replace((ConvertTo-Pct $sig), '<SIG-REDACTED>').Replace($sig, '<SIG-REDACTED>')
        $body = $body.Replace($script:AK, '<AK-REDACTED>')
        throw ('Aliyun RPC ' + $params['Action'] + ' failed' + $(if ($status) { ' http=' + $status } else { '' }) + $(if ($body) { ' body=' + $body } else { ' err=' + $why }))
    }
    if (-not $resp -or [string]::IsNullOrWhiteSpace([string]$resp.Content)) {
        throw ('Aliyun RPC ' + $params['Action'] + ' returned an empty response -- no evidence, so no pass.')
    }
    try {
        return ($resp.Content | ConvertFrom-Json)
    } catch {
        $c = [string]$resp.Content
        throw ('Aliyun RPC ' + $params['Action'] + ' returned a body that is not JSON: ' + $c.Substring(0, [Math]::Min(300, $c.Length)))
    }
}

switch ($Mode) {
    'FindInstance' {
        $regions = if ($RegionId) { @($RegionId) } else { @('cn-wulanchabu','cn-hangzhou','cn-shanghai','cn-beijing','cn-shenzhen','cn-qingdao','cn-zhangjiakou','cn-hongkong') }
        # Per-region capture. One region failing (no permission there, throttling, a dead endpoint)
        # must not abort the remaining regions -- but it must not be silently swallowed either: a
        # "not found" that skipped regions is not evidence of absence. Count what we could not ask.
        # security-hard-coded.md force item 3.
        $errs = New-Object System.Collections.ArrayList
        $okCount = 0
        foreach ($r in $regions) {
            try {
                $res = Invoke-Rpc @{ Action='DescribeInstances'; RegionId=$r }
                $okCount++
                # @() guard: a 200 response whose JSON lacks Instances yields $null, and a bare
                # $null has no dependable .Count.
                $hit = @($res.Instances.Instance | Where-Object { $_.PublicIpAddress.IpAddress -contains $Ip -or $_.EipAddress.IpAddress -eq $Ip })
            } catch {
                $m = [string]$_.Exception.Message
                if ($m.Length -gt 200) { $m = $m.Substring(0, 200) }
                [void]$errs.Add(($r + ': ' + $m))
                Write-Host ('region ' + $r + ' FAILED: ' + $m)
                continue
            }
            if ($hit.Count -gt 0) {
                Write-Host "Region: $r"
                $hit | ForEach-Object { Write-Host "Instance: $($_.InstanceId)  $($_.InstanceName)  $($_.OSType)/$($_.OSName)  Status:$($_.Status)" }
                return
            }
        }
        # Nothing was ever queried successfully => zero evidence => fail closed, never "not found".
        if ($okCount -eq 0) {
            Write-Host ('SEARCH-FAILED all ' + $regions.Count + ' region(s) errored, nothing was queried -- no evidence, so no "not found".')
            $errs | ForEach-Object { Write-Host ('  ' + $_) }
            exit 1
        }
        Write-Host "Instance with IP=$Ip not found"
        if ($errs.Count -gt 0) {
            Write-Host ('PARTIAL: only ' + $okCount + ' of ' + $regions.Count + ' region(s) answered, ' + $errs.Count + ' failed -- this is not proof of absence:')
            $errs | ForEach-Object { Write-Host ('  ' + $_) }
            exit 2
        }
    }
    'Send' {
        if (-not $CommandFile) { Write-Host 'Need -CommandFile'; exit 1 }
        $body = [IO.File]::ReadAllText($CommandFile)
        # SIZE LIMIT (learned the hard way, twice): the cap is on the SCRIPT ITSELF, not on
        # whatever string we hand the API. Aliyun allows ~18 KB of script content; with
        # ContentEncoding=Base64 the parameter may carry up to 24 KB of base64 (which decodes
        # back to those same ~18 KB). Two previous attempts blew this:
        #   1) the documented 194-line runner  -> script 10477 chars, sent as base64(UTF-16LE)
        #      = 27940 chars -> CmdContent.ExceedLimit
        #   2) the comment-stripped 151-line runner -> script 8565 chars, but STILL sent as
        #      base64(UTF-16LE) wrapped in iex(...) = 22920 chars -> CmdContent.ExceedLimit
        #      (the wrapper was pure overhead: it made the wire payload 2.7x the script)
        # So: encode the script as base64(UTF-8) -- 8565 chars -> 11420 -- and tell the API it
        # is Base64. No iex wrapper. RunPowerShellScript already runs the decoded content
        # inside powershell, so wrapping it in "powershell -EncodedCommand" or iex-of-base64
        # only ever added nesting (the nested spawn is refused on this box while the agent's
        # own powershell still works, and RunCommand then reports ExitCode:0/Status:Success --
        # a silent no-op).
        $b64 = [Convert]::ToBase64String([Text.Encoding]::UTF8.GetBytes($body))
        if ($b64.Length -gt 24576) { throw "CommandContent base64 $($b64.Length) exceeds 24576 (script cap ~18KB)" }
        Write-Host "Script: $CommandFile ($($body.Length) chars -> b64 $($b64.Length))  Timeout: ${TimeoutSec}s"
        $res = Invoke-Rpc @{
            Action='RunCommand'; RegionId=$(if ($RegionId) { $RegionId } else { 'cn-wulanchabu' })
            "InstanceId.1"=$InstanceId
            Type='RunPowerShellScript'
            ContentEncoding='Base64'
            CommandContent=$b64
            Timeout="$TimeoutSec"
            Name=$CommandName
        } '2014-05-26' 'POST'
        if ($res.InvokeId) { Write-Host "InvokeId: $($res.InvokeId)  CommandId: $($res.CommandId)" }
        else { Write-Host "FAILED: $($res | ConvertTo-Json -Depth 5)" }
    }
    'Invoke' {
        if (-not $InvokeId) { Write-Host 'Need -InvokeId'; exit 1 }
        $res = Invoke-Rpc @{ Action='DescribeInvocationResults'; InvokeId=$InvokeId; RegionId=$(if ($RegionId) { $RegionId } else { 'cn-wulanchabu' }) }
        if ($res.Invocation) {
            Write-Host "InvokeId: $InvokeId  Status: $($res.Invocation.InvokeStatus)  OK:$($res.Invocation.SuccessCount) FAIL:$($res.Invocation.FailedCount) RUNNING:$($res.Invocation.RunCount)"
        }
        foreach ($inv in $res.Invocation.InvocationResults.InvocationResult) {
            Write-Host ""
            Write-Host "===== Instance $($inv.InstanceId)  ExitCode: $($inv.ExitCode)  Status: $($inv.InvocationStatus) ====="
            if ($inv.Output) {
                # $otxt, NOT $raw: PS variable names are case-insensitive, and a [switch]$Raw
                # in the param block silently turned the old `$raw = <string>` assignment into
                # an ArgumentTransformationMetadataException -- Output was there, ExitCode was 0,
                # and all we saw was "False". Never name a local after a declared parameter.
                $otxt = [Text.Encoding]::UTF8.GetString([Convert]::FromBase64String([string]$inv.Output))
                if ($otxt -match 'CLIXML|<Objs') {
                    $msgs = [regex]::Matches($otxt, '<S(?: N="Message"| S="Error")?>((?s).*?)</S>') | ForEach-Object { $_.Groups[1].Value }
                    if ($msgs) { $clean = $msgs } else { $clean = @($otxt) }
                } else {
                    $clean = @($otxt)
                }
                Write-Host (($clean -join "`n") -replace '&gt;','>' -replace '&lt;','<' -replace '&quot;','"')
            }
            if ($inv.ErrorInfo) { Write-Host "ERROR: $($inv.ErrorInfo)" -ForegroundColor Red }
        }
    }
    'SGQuery' {
        # query security group of an instance (and its inbound rules if -SecurityGroupId given)
        if (-not $RegionId) { Write-Host 'Need -RegionId'; exit 1 }
        if ($SecurityGroupId) {
            $res = Invoke-Rpc @{ Action='DescribeSecurityGroupAttribute'; RegionId=$RegionId; SecurityGroupId=$SecurityGroupId; Direction='ingress' }
            $res.Permissions.Permission | ForEach-Object {
                Write-Host ("  " + $_.IpProtocol + "/" + $_.PortRange + "  src=" + $_.SourceCidrIp + "  policy=" + $_.Policy + "  prio=" + $_.Priority + "  id=" + $_.SecurityGroupRuleId + "  desc=" + $_.Description)
            }
            if (-not $res.Permissions.Permission) { Write-Host '  (no ingress rules)' }
        } else {
            # DescribeInstances filters by InstanceIds, which is a JSON ARRAY STRING ('["i-xxx"]').
            # There is no InstanceId.N parameter for this action: the server silently ignores it,
            # answers 200 with the whole region's list, and the old "[0]" below then reported an
            # unrelated machine as if it were the one asked for (reproduced 2026-11-18: querying
            # the old box's id printed the third box). Fix the filter AND assert the read-back.
            $res = Invoke-Rpc @{ Action='DescribeInstances'; RegionId=$RegionId; InstanceIds=('["' + $InstanceId + '"]') }
            # @() guard: a 200 response whose JSON simply lacks Instances would otherwise
            # throw "Cannot index into a null array" instead of falling to the else branch.
            # Trust only an object whose own InstanceId equals the requested one. Never fall
            # back to "the first row" -- that fallback is exactly the bug above. Fail closed.
            $ins = @($res.Instances.Instance | Where-Object { $_.InstanceId -eq $InstanceId })[0]
            if ($ins) {
                Write-Host ("Instance: " + $ins.InstanceId + "  Status: " + $ins.Status + "  SG: " + ($ins.SecurityGroupIds.SecurityGroupId -join ', '))
                Write-Host ("Spec: " + $ins.InstanceType + "  CPU=" + $ins.Cpu + "  MemMB=" + $ins.Memory + "  Started=" + $ins.StartTime)
            } else {
                Write-Host ('instance not found: ' + $InstanceId + ' -- the response carried ' + @($res.Instances.Instance).Count + ' instance(s), none of them this id')
                exit 1
            }
        }
    }
    'SGAuth' {
        # authorize one inbound rule: SGAuth -SecurityGroupId sg-xxx -SourceCidrIp 1.2.3.4/32 -PortRange 3389/3389
        if (-not $RegionId -or -not $SecurityGroupId -or -not $SourceCidrIp) { Write-Host 'Need -RegionId -SecurityGroupId -SourceCidrIp'; exit 1 }
        $res = Invoke-Rpc @{
            Action='AuthorizeSecurityGroup'; RegionId=$RegionId; SecurityGroupId=$SecurityGroupId
            'Permissions.1.IpProtocol'=$IpProtocol
            'Permissions.1.PortRange'=$PortRange
            'Permissions.1.SourceCidrIp'=$SourceCidrIp
            'Permissions.1.Policy'='Accept'
            'Permissions.1.Priority'='1'
            'Permissions.1.NicType'=$NicType
            'Permissions.1.Description'='RDP-from-pc'
        }
        if ($res.RequestId) { Write-Host ("SG rule authorized: " + $IpProtocol + "/" + $PortRange + " <- " + $SourceCidrIp + "  RequestId=" + $res.RequestId) }
        else { Write-Host ("FAILED: " + ($res | ConvertTo-Json -Depth 5)) }
    }
    'SGRevoke' {
        # revoke one inbound rule: SGRevoke -SecurityGroupId sg-xxx -SourceCidrIp 0.0.0.0/0 -PortRange 3389/3389
        #
        # RevokeSecurityGroup locates the rule by its FULL tuple (protocol, port range, source
        # cidr, nic type, policy, priority). Leaving Priority out makes the API default it to 1,
        # so revoking a rule that really carries prio=100 -- which is every Aliyun-generated
        # "System created rule." -- matched nothing and STILL returned HTTP 200 with a RequestId.
        # A RequestId is therefore not evidence of deletion. Pass -Priority explicitly, and trust
        # only the read-back assertion below.
        if (-not $RegionId -or -not $SecurityGroupId -or -not $SourceCidrIp) { Write-Host 'Need -RegionId -SecurityGroupId -SourceCidrIp'; exit 1 }
        $res = Invoke-Rpc @{
            Action='RevokeSecurityGroup'; RegionId=$RegionId; SecurityGroupId=$SecurityGroupId
            'Permissions.1.IpProtocol'=$IpProtocol
            'Permissions.1.PortRange'=$PortRange
            'Permissions.1.SourceCidrIp'=$SourceCidrIp
            'Permissions.1.NicType'=$NicType
            'Permissions.1.Policy'='Accept'
            'Permissions.1.Priority'=$Priority
        }
        if (-not $res.RequestId) { Write-Host ("FAILED: " + ($res | ConvertTo-Json -Depth 5)); exit 1 }
        Write-Host ("SG revoke accepted: " + $IpProtocol + "/" + $PortRange + " <- " + $SourceCidrIp + " nic=" + $NicType + " prio=" + $Priority + "  RequestId=" + $res.RequestId)
        $chk = Invoke-Rpc @{ Action='DescribeSecurityGroupAttribute'; RegionId=$RegionId; SecurityGroupId=$SecurityGroupId; Direction='ingress' }
        $left = @($chk.Permissions.Permission | Where-Object {
                $_.IpProtocol -eq $IpProtocol -and $_.PortRange -eq $PortRange -and
                $_.SourceCidrIp -eq $SourceCidrIp -and [string]$_.Priority -eq $Priority
            })
        if ($left.Count -eq 0) {
            Write-Host ("VERIFIED: rule is gone (proto=" + $IpProtocol + " port=" + $PortRange + " src=" + $SourceCidrIp + " prio=" + $Priority + ")")
        } else {
            Write-Host ("STILL-PRESENT: " + $left.Count + " rule(s) still match -- the revoke was a NO-OP. Re-check the tuple (priority / policy / nicType).")
            exit 1
        }
    }
    'InstVpc' {
        # read-only: print the instance's VpcId / VSwitchId / SG membership (needed before SGCreate).
        # Added 2026-11-18 for the third-box mount; touches nothing.
        if (-not $RegionId) { Write-Host 'Need -RegionId'; exit 1 }
        # InstanceIds is the only instance filter DescribeInstances honours (see SGQuery). The
        # "InstanceId.1" this used to send is silently ignored, the whole region comes back, and
        # [0] then reports some other box's VpcId / VSwitchId / SG as if they were this one's --
        # which is worse than an error here, because SGCreate consumes these values.
        $res = Invoke-Rpc @{ Action='DescribeInstances'; RegionId=$RegionId; InstanceIds=('["' + $InstanceId + '"]') }
        $ins = @($res.Instances.Instance | Where-Object { $_.InstanceId -eq $InstanceId })[0]
        if (-not $ins) { Write-Host ('instance not found: ' + $InstanceId); exit 1 }
        Write-Host ("Instance: " + $ins.InstanceId + "  VpcId=" + $ins.VpcAttributes.VpcId + "  VSwitchId=" + $ins.VpcAttributes.VSwitchId + "  SG: " + ($ins.SecurityGroupIds.SecurityGroupId -join ', '))
    }
    'SGCreate' {
        # create a NEW standalone security group in an existing VPC. Additive only --
        # never modifies or deletes any existing group (step-3 ruling: only-add, separate group).
        if (-not $RegionId -or -not $VpcId) { Write-Host 'Need -RegionId -VpcId'; exit 1 }
        $name = if ($SecurityGroupName) { $SecurityGroupName } else { 'sg-pcshare' }
        $res = Invoke-Rpc @{ Action='CreateSecurityGroup'; RegionId=$RegionId; VpcId=$VpcId; SecurityGroupName=$name; Description='pcshare SFTP/RDP from PC egress only' }
        if (-not $res.SecurityGroupId) { Write-Host ("FAILED: " + ($res | ConvertTo-Json -Depth 5)); exit 1 }
        Write-Host ("Created: " + $res.SecurityGroupId + "  name=" + $name + "  RequestId=" + $res.RequestId)
        # A RequestId is not evidence (see SGRevoke). Read the group back before claiming success.
        $chk = Invoke-Rpc @{ Action='DescribeSecurityGroups'; RegionId=$RegionId; SecurityGroupId=$res.SecurityGroupId }
        $g = @($chk.SecurityGroups.SecurityGroup)[0]
        if ($g) { Write-Host ("VERIFIED: " + $g.SecurityGroupId + "  name=" + $g.SecurityGroupName + "  vpc=" + $g.VpcId) }
        else { Write-Host 'VERIFY-FAILED: group absent from DescribeSecurityGroups read-back'; exit 1 }
    }
    'SGJoin' {
        # add the instance to an ADDITIONAL security group. JoinSecurityGroup extends membership;
        # it never replaces it, so the pre-existing shared group stays untouched.
        if (-not $RegionId -or -not $SecurityGroupId) { Write-Host 'Need -RegionId -SecurityGroupId'; exit 1 }
        $res = Invoke-Rpc @{ Action='JoinSecurityGroup'; RegionId=$RegionId; InstanceId=$InstanceId; SecurityGroupId=$SecurityGroupId }
        if (-not $res.RequestId) { Write-Host ("FAILED: " + ($res | ConvertTo-Json -Depth 5)); exit 1 }
        Write-Host ("Join accepted: " + $InstanceId + " -> " + $SecurityGroupId + "  RequestId=" + $res.RequestId)
        Start-Sleep -Seconds 3
        $chk = Invoke-Rpc @{ Action='DescribeInstances'; RegionId=$RegionId; InstanceIds=('["' + $InstanceId + '"]') }
        # Assert against THIS instance. With the old "InstanceId.1" the filter was ignored, so the
        # assertion inspected whatever box happened to be first in the region and printed VERIFIED
        # regardless of what this join actually did (the third-box join on 2026-11-18 passed
        # falsely; its membership was true by other evidence, not by this check). Fail closed.
        $me = @($chk.Instances.Instance | Where-Object { $_.InstanceId -eq $InstanceId })[0]
        if (-not $me) { Write-Host ('VERIFY-FAILED: ' + $InstanceId + ' absent from the read-back -- the join cannot be confirmed'); exit 1 }
        $ids = @($me.SecurityGroupIds.SecurityGroupId)
        Write-Host ("SG membership now: " + ($ids -join ', '))
        if ($ids -contains $SecurityGroupId) { Write-Host 'VERIFIED: instance is a member of the new group' }
        else { Write-Host 'VERIFY-FAILED: new group not in membership list -- the join was a NO-OP'; exit 1 }
    }
    'SendFile' {
        # Carry a file to the instance OUTSIDE the RunCommand command-text limit. Added for
        # zysec1rot1: its runner measures 25583 raw / 34112 b64, past RunCommand's 18432 raw /
        # 24576 b64, and every in-budget exit was measured and failed (notes N4 L6(M)). The user
        # ruled to add this channel rather than cut inherited verification.
        #
        # TWO THINGS THIS MODE DELIBERATELY DOES NOT CLAIM:
        #  1) The real Content ceiling has NEVER been measured from this repository, so no
        #     number is hardcoded as a pre-flight throw the way Send does with 24576. Aliyun's
        #     docs say 32 KB after base64; 34112 would be 1344 past that. Whether that is the
        #     actual server-side rule is exactly what the API reply will tell us, so a small
        #     probe is sent first and the reply governs. Do not guess a number into existence.
        #  2) An InvokeId is NOT evidence the file landed. RevokeSecurityGroup already taught
        #     that a RequestId is not evidence a rule was deleted (see SGRevoke above). Poll
        #     FileStatus for the ErrorCode, and for anything load-bearing read the file back
        #     from the instance and compare its byte count and hash against the local file.
        if (-not $CommandFile -or -not $TargetDir) { Write-Host 'Need -CommandFile -TargetDir'; exit 1 }
        # Base64 of the RAW BYTES, never of a ReadAllText string: re-reading as text would let a
        # BOM or a CRLF/LF difference silently change what lands on disk, and this channel is
        # being used precisely to deliver a byte-exact runner.
        $bytes = [IO.File]::ReadAllBytes($CommandFile)
        $b64 = [Convert]::ToBase64String($bytes)
        $fn = if ($FileName) { $FileName } else { [IO.Path]::GetFileName($CommandFile) }
        # SHA1 via [..SHA1]::Create(), and hex built by hand: Convert.ToHexString is .NET 5+,
        # and this box is PowerShell 5.1 on .NET Framework 4.8, where it does not exist. Same
        # reason nothing here uses the newer System.* cryptography shorthands.
        $sha = [System.Security.Cryptography.SHA1]::Create().ComputeHash($bytes)
        $sha12 = (-join ($sha | ForEach-Object { $_.ToString('x2') })).Substring(0,12)
        Write-Host ("SendFile: " + $CommandFile + " (" + $bytes.Length + " bytes -> b64 " + $b64.Length + ") -> " + $TargetDir + "\" + $fn)
        Write-Host ("local sha12=" + $sha12 + "  ContentType=" + $ContentType + " Overwrite=" + $Overwrite + " Timeout=" + $TimeoutSec)
        $sf = @{
            Action='SendFile'; RegionId=$(if ($RegionId) { $RegionId } else { 'cn-wulanchabu' })
            "InstanceId.1"=$InstanceId
            Name=$fn
            TargetDir=$TargetDir
            Content=$b64
            ContentType=$ContentType
            Overwrite=$Overwrite
            Timeout="$TimeoutSec"
        }
        # FileMode / Username / Group are Linux-side notions; omit rather than send a default
        # that this Windows instance never asked for and that might trip InvalidParameter.
        if ($FileMode) { $sf['FileMode'] = $FileMode }
        $res = Invoke-Rpc $sf '2014-05-26' 'POST'
        if ($res.InvokeId) {
            Write-Host "InvokeId: $($res.InvokeId)  CommandId: $($res.CommandId)"
            Write-Host 'InvokeId is NOT proof of delivery. Verify: FileStatus -InvokeId <id>'
        } else { Write-Host "FAILED: $($res | ConvertTo-Json -Depth 5)" }
    }
    'FileStatus' {
        # Read-back for SendFile. The exact response shape of DescribeSendFileResults has never
        # been observed from this repository, so the raw JSON is ALWAYS printed and the status
        # line is regexed out of it rather than parsed through invented property paths. A
        # wrapper may match on the Status: line; a human reads the JSON.
        if (-not $InvokeId) { Write-Host 'Need -InvokeId'; exit 1 }
        $res = Invoke-Rpc @{ Action='DescribeSendFileResults'; InvokeId=$InvokeId; RegionId=$(if ($RegionId) { $RegionId } else { 'cn-wulanchabu' }) }
        if (-not $res.RequestId) { Write-Host "FAILED: $($res | ConvertTo-Json -Depth 5)"; exit 1 }
        $js = $res | ConvertTo-Json -Depth 8
        Write-Host $js
        if ($js -match '"InvocationStatus":\s*"([^"]*)"') { Write-Host ("Status: " + $Matches[1]) } else { Write-Host 'Status: UNKNOWN' }
        if ($js -match '"ErrorCode":\s*"([^"]*)"') { Write-Host ("ErrorCode: " + $Matches[1]) } else { Write-Host 'ErrorCode: NONE' }
        if ($js -match '"ErrorInfo":\s*"([^"]*)"') { Write-Host ("ErrorInfo: " + $Matches[1]) } else { Write-Host 'ErrorInfo: NONE' }
    }
    default { Write-Host "Unknown mode: $Mode (FindInstance|Invoke|Send|SendFile|FileStatus|SGQuery|SGAuth|SGRevoke|InstVpc|SGCreate|SGJoin)" }
}

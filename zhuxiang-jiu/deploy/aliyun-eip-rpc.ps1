# Aliyun VPC/EIP RPC helper(EIP 切换): Query / Allocate / Associate / Unassociate / Release
# Usage: powershell -File aliyun-eip-rpc.ps1 Query
#        powershell -File aliyun-eip-rpc.ps1 Allocate
#        powershell -File aliyun-eip-rpc.ps1 Associate -AllocationId <id>
#        powershell -File aliyun-eip-rpc.ps1 Unassociate -AllocationId <id>
#        powershell -File aliyun-eip-rpc.ps1 Release -AllocationId <id>
param(
    [Parameter(Position=0)][string]$Mode = 'Query',
    [string]$AllocationId = '',
    [string]$VSwitchId = '',
    [string]$SecurityGroupId = '',
    [string]$EniId = '',
    [string]$RegionId = 'cn-wulanchabu',
    [string]$InstanceId = 'i-0jl2lh29xbe4d0sownat'
)
$script:AK = $env:ALIYUN_AK_ID
$script:SK = $env:ALIYUN_AK_SECRET
if (-not $script:AK -or -not $script:SK) { throw 'set ALIYUN_AK_ID / ALIYUN_AK_SECRET first' }

function ConvertTo-Pct([string]$s) {
    return [Uri]::EscapeDataString($s).Replace('+','%20').Replace('*','%2A').Replace('%7E','~')
}

function Invoke-VpcRpc([hashtable]$params) {
    $p = @{
        AccessKeyId      = $script:AK
        Action           = $params['Action']
        Format           = 'JSON'
        Version          = '2016-04-28'
        SignatureMethod  = 'HMAC-SHA1'
        SignatureVersion = '1.0'
        SignatureNonce   = [Guid]::NewGuid().ToString('N')
        Timestamp        = (Get-Date).ToUniversalTime().ToString('yyyy-MM-ddTHH:mm:ssZ')
    }
    foreach ($k in $params.Keys) { if ($k -ne 'Action') { $p[$k] = $params[$k] } }
    $sorted = $p.GetEnumerator() | Sort-Object Key
    $canon = ($sorted | ForEach-Object { "$(ConvertTo-Pct $_.Key)=$(ConvertTo-Pct ([string]$_.Value))" }) -join '&'
    $sts = "GET&$(ConvertTo-Pct '/')&$(ConvertTo-Pct $canon)"
    $hmac = New-Object System.Security.Cryptography.HMACSHA1
    $hmac.Key = [Text.Encoding]::UTF8.GetBytes($script:SK + '&')
    $sig = [Convert]::ToBase64String($hmac.ComputeHash([Text.Encoding]::UTF8.GetBytes($sts)))
    $apiHost = "vpc.$RegionId.aliyuncs.com"
    $url = "https://$apiHost/?$canon&Signature=$(ConvertTo-Pct $sig)"
    try {
        $resp = Invoke-WebRequest $url -UseBasicParsing -TimeoutSec 30
        return ($resp.Content | ConvertFrom-Json)
    } catch {
        $body = ''
        try { $body = $_.Exception.Response.GetResponseStream() | ForEach-Object { (New-Object IO.StreamReader($_)).ReadToEnd() } } catch {}
        Write-Host ('HTTP-ERR-BODY: ' + $body)
        throw
    }
}

function Invoke-EcsRpc([hashtable]$params, [string]$version = '2014-05-26') {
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
    $sts = "GET&$(ConvertTo-Pct '/')&$(ConvertTo-Pct $canon)"
    $hmac = New-Object System.Security.Cryptography.HMACSHA1
    $hmac.Key = [Text.Encoding]::UTF8.GetBytes($script:SK + '&')
    $sig = [Convert]::ToBase64String($hmac.ComputeHash([Text.Encoding]::UTF8.GetBytes($sts)))
    $url = "https://ecs.$RegionId.aliyuncs.com/?$canon&Signature=$(ConvertTo-Pct $sig)"
    $resp = Invoke-WebRequest $url -UseBasicParsing -TimeoutSec 30
    return ($resp.Content | ConvertFrom-Json)
}

switch ($Mode) {
    'Query' {
        # 实例公网形态 + 现有 EIP 列表
        $res = Invoke-EcsRpc @{ Action='DescribeInstances'; RegionId=$RegionId; "InstanceId.1"=$InstanceId }
        $inst = $res.Instances.Instance[0]
        Write-Host ('=== 实例公网形态 ===')
        Write-Host ('PublicIpAddress=' + ($inst.PublicIpAddress.IpAddress -join ','))
        Write-Host ('EipAddress=' + $inst.EipAddress.IpAddress + ' AllocationId=' + $inst.EipAddress.AllocationId + ' ChargeType=' + $inst.InstanceType + '/' + $inst.InternetChargeType)
        Write-Host ('VSwitchId=' + $inst.VpcAttributes.VSwitchId)
        Write-Host ('SecurityGroupIds=' + ($inst.SecurityGroupIds.SecurityGroupId -join ','))
        $enis = Invoke-EcsRpc @{ Action='DescribeNetworkInterfaces'; RegionId=$RegionId; "InstanceId.1"=$InstanceId }
        Write-Host ('=== 实例全部 ENI ===')
        if ($enis.NetworkInterfaceSets.NetworkInterfaceSet) {
            $enis.NetworkInterfaceSets.NetworkInterfaceSet | ForEach-Object {
                Write-Host ('ENI=' + $_.NetworkInterfaceId + ' Type=' + $_.Type + ' Status=' + $_.Status + ' PrimaryIp=' + $_.PrimaryIpAddress)
            }
        } else { Write-Host '(无)' }
        $eips = Invoke-VpcRpc @{ Action='DescribeEipAddresses'; RegionId=$RegionId; PageSize='20' }
        Write-Host ('=== 账号 EIP 列表 ===')
        $eips.EipAddresses.EipAddress | ForEach-Object {
            Write-Host ('EIP=' + $_.IpAddress + ' AllocId=' + $_.AllocationId + ' Status=' + $_.Status + ' InstanceId=' + $_.InstanceId + ' ChargeType=' + $_.InternetChargeType)
        }
    }
    'Convert' {
        # 分配公网 IP -> EIP(转换后可解绑切换; 此 API 属 ECS 产品族)
        $res = Invoke-EcsRpc @{ Action='ConvertNatPublicIpToEip'; RegionId=$RegionId; InstanceId=$InstanceId }
        if ($res.Code) { Write-Host ('CONVERT-ERR: ' + $res.Code + ' ' + $res.Message); exit 1 }
        Write-Host ('CONVERT-OK: ' + ($res | ConvertTo-Json -Depth 3))
    }
    'CreateENI' {
        # 辅助 ENI: 需 -VSwitchId -SecurityGroupId
        $res = Invoke-VpcRpc @{ Action='CreateNetworkInterface'; RegionId=$RegionId; VSwitchId=$VSwitchId; SecurityGroupId=$SecurityGroupId }
        if ($res.Code) { Write-Host ('ENI-CREATE-ERR: ' + $res.Code + ' ' + $res.Message); exit 1 }
        Write-Host ('NEW_ENI=' + $res.NetworkInterfaceId)
    }
    'AttachENI' {
        $res = Invoke-EcsRpc @{ Action='AttachNetworkInterface'; RegionId=$RegionId; InstanceId=$InstanceId; NetworkInterfaceId=$EniId }
        if ($res.Code) { Write-Host ('ENI-ATTACH-ERR: ' + $res.Code + ' ' + $res.Message); exit 1 }
        Write-Host 'ENI-ATTACH-OK'
    }
    'AssociateEni' {
        # EIP 绑 ENI(直连模式)
        $res = Invoke-VpcRpc @{ Action='AssociateEipAddress'; RegionId=$RegionId; AllocationId=$AllocationId; NetworkInterfaceId=$EniId; Mode='Nat' }
        if ($res.Code) { Write-Host ('ASSOC-ENI-ERR: ' + $res.Code + ' ' + $res.Message); exit 1 }
        Write-Host 'ASSOC-ENI-OK'
    }
    'Allocate' {
        $res = Invoke-VpcRpc @{ Action='AllocateEipAddress'; RegionId=$RegionId; Bandwidth='100'; InternetChargeType='PayByTraffic' }
        if ($res.Code) { Write-Host ('ALLOC-ERR: ' + $res.Code + ' ' + $res.Message); exit 1 }
        Write-Host ('NEW_EIP=' + $res.EipAddress + ' AllocationId=' + $res.AllocationId)
    }
    'Associate' {
        $res = Invoke-VpcRpc @{ Action='AssociateEipAddress'; RegionId=$RegionId; AllocationId=$AllocationId; InstanceId=$InstanceId }
        if ($res.Code) { Write-Host ('ASSOC-ERR: ' + $res.Code + ' ' + $res.Message); exit 1 }
        Write-Host 'ASSOC-OK'
    }
    'Unassociate' {
        $res = Invoke-VpcRpc @{ Action='UnassociateEipAddress'; RegionId=$RegionId; AllocationId=$AllocationId; InstanceId=$InstanceId }
        if ($res.Code) { Write-Host ('UNASSOC-ERR: ' + $res.Code + ' ' + $res.Message); exit 1 }
        Write-Host 'UNASSOC-OK'
    }
    'Release' {
        $res = Invoke-VpcRpc @{ Action='ReleaseEipAddress'; RegionId=$RegionId; AllocationId=$AllocationId }
        if ($res.Code) { Write-Host ('REL-ERR: ' + $res.Code + ' ' + $res.Message); exit 1 }
        Write-Host 'RELEASE-OK'
    }
    default { Write-Host 'Usage: Query|Allocate|Associate|Unassociate|Release -AllocationId <id>' }
}
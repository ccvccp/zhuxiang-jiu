# [ENI 激活] PnP 重扫描识别辅助网卡 + DHCP 取 IP
$ErrorActionPreference = 'Continue'
Write-Host '=== PnP 扫描 ==='
pnputil /scan-devices 2>&1 | ForEach-Object { Write-Host $_ }
Start-Sleep -Seconds 8
Write-Host '=== 扫描后网卡 ==='
Get-NetAdapter | ForEach-Object {
    Write-Host ('adapter=' + $_.Name + ' status=' + $_.Status + ' mac=' + $_.MacAddress)
    $ips = (Get-NetIPAddress -InterfaceIndex $_.ifIndex -AddressFamily IPv4 -ErrorAction SilentlyContinue) | Select-Object -First 3
    foreach ($ip in $ips) { Write-Host ('  ip=' + $ip.IPAddress + '/' + $ip.PrefixLength) }
}
Write-Host '=== 未识别设备检查 ==='
Get-PnpDevice -Class Net -ErrorAction SilentlyContinue | Where-Object { $_.Status -ne 'OK' } | ForEach-Object {
    Write-Host ('pnp=' + $_.FriendlyName + ' status=' + $_.Status)
    Enable-PnpDevice -InstanceId $_.InstanceId -Confirm:$false -ErrorAction SilentlyContinue
    Write-Host ('  tried enable: ' + $_.FriendlyName)
}
Start-Sleep -Seconds 5
Write-Host '=== 最终网卡状态 ==='
Get-NetAdapter | ForEach-Object {
    $ips = (Get-NetIPAddress -InterfaceIndex $_.ifIndex -AddressFamily IPv4 -ErrorAction SilentlyContinue) | Select-Object -First 3
    Write-Host ($_.Name + ' ' + $_.Status + ' mac=' + $_.MacAddress + ' ips=' + (($ips | ForEach-Object { $_.IPAddress }) -join ','))
}
Write-Host 'ENI-ACTIVATE-DONE'
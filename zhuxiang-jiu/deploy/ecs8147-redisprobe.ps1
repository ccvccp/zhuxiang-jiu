param()
# ECS Redis 键空间盘点(只读)
$r = 'redis-cli'
$try = @('C:\Program Files\Redis\redis-cli.exe', 'C:\redis\redis-cli.exe', 'C:\tools\redis\redis-cli.exe')
foreach ($t in $try) { if (Test-Path $t) { $r = $t; break } }
Write-Host ("redis-cli: " + $r)
Write-Host ("dbsize: " + (& $r dbsize))
Write-Host "-- pattern 统计 top30 --"
$keys = & $r --scan
Write-Host ("scan-total: " + ($keys | Measure-Object).Count)
$keys | ForEach-Object { ($_ -split ':')[0..1] -join ':' } | Group-Object | Sort-Object Count -Descending | Select-Object -First 30 | ForEach-Object { Write-Host ("{0,7} {1}" -f $_.Count, $_.Name) }
Write-Host "-- member/product/pay 计数 --"
foreach ($pat in @('*member*','zhuxiang:product:*','*pay*','*order*')) {
    $c = (& $r --scan --pattern $pat | Measure-Object).Count
    Write-Host ("$pat : $c")
}
Write-Host 'ECS-REDIS-PROBE-DONE'

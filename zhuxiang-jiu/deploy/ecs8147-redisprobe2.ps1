param()
# ECS Redis 键空间盘点 v2(KEYS pattern, --scan 不可用)
$r = 'C:\redis\redis-cli.exe'
Write-Host ("dbsize: " + (& $r dbsize))
foreach ($pat in @('*member*','zhuxiang:product*','*pay*','*order*','zhuxiang:knowledge:entry*','*traffic:influencer*')) {
    $res = & $r KEYS $pat
    $c = if ($res) { @($res).Count } else { 0 }
    Write-Host ("KEYS $pat : $c")
}
Write-Host '-- 前缀抽样(前200键的两段前缀统计) --'
$samp = & $r KEYS 'zhuxiang:*'
if ($samp) {
    $samp | Select-Object -First 500 | ForEach-Object { ($_ -split ':')[0..1] -join ':' } | Group-Object | Sort-Object Count -Descending | Select-Object -First 15 | ForEach-Object { Write-Host ("{0,6} {1}" -f $_.Count, $_.Name) }
    Write-Host ("zhuxiang:* total: " + @($samp).Count)
}
Write-Host 'ECS-REDIS-PROBE2-DONE'

# ECS: 结算 mock 商品兜底(bundle 替换) + common chunk 破缓存
$ErrorActionPreference = 'Stop'
$enc = [Text.UTF8Encoding]::new($false)
$OLD = '){t.n=1;break}throw new Error("商品不存在: "+e.id);case 1:'
$NEW = '){t.n=1;break}n={id:e.id,stock:9999};case 1:'
foreach ($f in @('C:\www\dist\js\common.0ad2fc19.js', 'C:\www\dist\js\common.de40aaca.js')) {
    if (Test-Path $f) {
        Copy-Item $f "$f.bak-notfound" -Force
        $c = [IO.File]::ReadAllText($f)
        $n = $c.Replace($OLD, $NEW)
        [IO.File]::WriteAllText($f, $n, $enc)
        $after = [IO.File]::ReadAllText($f)
        Write-Host ((Split-Path $f -Leaf) + ': 兜底=' + ($after -match 'stock:9999') + ' 残留throw=' + ($after.Contains($OLD)))
    }
}
# nginx: server 块内插入 no-cache location
$conf = 'C:\nginx\conf\site-proxy.conf'
if (-not (Test-Path $conf)) { Write-Host '!! conf 不存在, 列出:'; Get-ChildItem C:\nginx\conf\*.conf | ForEach-Object { Write-Host $_.Name }; exit 1 }
Copy-Item $conf "$conf.bak-notfound" -Force
$s = [IO.File]::ReadAllText($conf)
if ($s -notmatch 'common\.0ad2fc19\.js') {
    $ins = "# [2026-10-19] 结算mock修复chunk破缓存(bundle热修)`r`n    location = /js/common.0ad2fc19.js { add_header Cache-Control `"no-cache, must-revalidate`"; }`r`n    location = /js/common.de40aaca.js { add_header Cache-Control `"no-cache, must-revalidate`"; }`r`n    "
    $i = $s.IndexOf('location')
    if ($i -lt 0) { Write-Host '!! 未找到 location 锚点'; exit 1 }
    $s = $s.Insert($i, $ins)
    [IO.File]::WriteAllText($conf, $s, $enc)
}
$test = cmd /c "cd /d C:\nginx && nginx.exe -t 2>&1"
Write-Host ("nginx -t: " + ($test -join ' '))
if ($LASTEXITCODE -eq 0) {
    cmd /c "cd /d C:\nginx && nginx.exe -s reload"
    Start-Sleep -Seconds 2
    $h = curl.exe -s -I -m 8 -H 'Host: zxjiu.com' 'http://127.0.0.1/js/common.0ad2fc19.js' | Select-String 'cache-control'
    Write-Host ('chunk cache-control: ' + $h)
} else {
    Write-Host '!! nginx -t 失败, 回滚'
    Copy-Item "$conf.bak-notfound" $conf -Force
    cmd /c "cd /d C:\nginx && nginx.exe -s reload"
    exit 1
}
Write-Host 'COFIX-ECS-DONE'

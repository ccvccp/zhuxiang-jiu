# ECS 客服号替换(js bundle) + app.html 引用破缓存
$ErrorActionPreference = 'Stop'
$enc = [Text.UTF8Encoding]::new($false)
foreach ($f in @('C:\www\dist\js\app.b984e24b.js', 'C:\www\dist\js\app.b1018f82.js')) {
    if (Test-Path $f) {
        Copy-Item $f "$f.bak-phone" -Force
        $c = [IO.File]::ReadAllText($f)
        $n = $c -replace '400-888-XXXX', '4009025669'
        [IO.File]::WriteAllText($f, $n, $enc)
        Write-Host ((Split-Path $f -Leaf) + ': 替换后含新号=' + ([IO.File]::ReadAllText($f) -match '4009025669') + ' 残留占位=' + ([IO.File]::ReadAllText($f) -match '400-888-XXXX'))
    }
}
$h = 'C:\www\dist\app.html'
$hc = [IO.File]::ReadAllText($h)
$hc = $hc -replace '/js/app\.b984e24b\.js(\?v=ph20261019)?', '/js/app.b984e24b.js?v=ph20261019'
[IO.File]::WriteAllText($h, $hc, $enc)
$code = curl.exe -s -o NUL -w '%{http_code}' -m 10 -H 'Host: zxjiu.com' 'http://127.0.0.1/app.html'
Write-Host ('app.html: v引用=' + ([IO.File]::ReadAllText($h) -match 'b984e24b\.js\?v=ph20261019') + ' http=' + $code)
Write-Host 'PHONE-ECS-DONE'

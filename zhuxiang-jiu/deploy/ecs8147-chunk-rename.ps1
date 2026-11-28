# ECS: common chunk 换名破缓存 + app.js 引用改新名 + app.html v升位
$ErrorActionPreference = 'Stop'
$enc = [Text.UTF8Encoding]::new($false)
Copy-Item 'C:\www\dist\js\common.0ad2fc19.js' 'C:\www\dist\js\common.k1f0c2a9.js' -Force
Copy-Item 'C:\www\dist\js\common.de40aaca.js' 'C:\www\dist\js\common.k2e1d3b0.js' -Force
$aj = 'C:\www\dist\js\app.b984e24b.js'
$c = [IO.File]::ReadAllText($aj)
$n = $c.Replace('0ad2fc19', 'k1f0c2a9').Replace('de40aaca', 'k2e1d3b0')
[IO.File]::WriteAllText($aj, $n, $enc)
$a2 = [IO.File]::ReadAllText($aj)
Write-Host ('app.js 旧名残留: ' + ($a2.Contains('0ad2fc19') -or $a2.Contains('de40aaca')))
$h = 'C:\www\dist\app.html'
$hc = [IO.File]::ReadAllText($h).Replace('app.b984e24b.js?v=ph20261019', 'app.b984e24b.js?v=co20261019')
[IO.File]::WriteAllText($h, $hc, $enc)
Write-Host ('app.html v: ' + ([regex]::Match([IO.File]::ReadAllText($h), 'b984e24b\.js\?v=\w+').Value))
foreach ($f in @('C:\www\dist\js\common.k1f0c2a9.js', 'C:\www\dist\js\common.k2e1d3b0.js')) {
    $code = curl.exe -s -o NUL -w '%{http_code}' -m 8 -H 'Host: zxjiu.com' ("http://127.0.0.1/js/" + (Split-Path $f -Leaf))
    Write-Host ((Split-Path $f -Leaf) + ': ' + $code + ' 兜底=' + ([IO.File]::ReadAllText($f) -match 'stock:9999'))
}
Write-Host 'CREN-ECS-DONE'

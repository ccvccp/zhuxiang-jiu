# ECS 本机验证: 首页与同盟商城页的竹里清境(同盟臻选)标记
foreach ($f in @('index.html', 'official.html', 'alliance-mall.html')) {
    $c = [IO.File]::ReadAllText("C:\www\dist\$f")
    $code = curl.exe -s -o NUL -w '%{http_code}' -m 10 -H 'Host: zxjiu.com' "http://127.0.0.1/$f"
    if ($f -eq 'alliance-mall.html') {
        $ok = ($c -match 'renderShop') -and ($c -match 'focusPid') -and ($c -match 'allianceMall\.cart')
    } else {
        $ok = ($c -match 'data-alpid') -and ($c -match 'shop=\$\{p\.merchantId\}&pid=\$\{p\.productId\}')
    }
    Write-Host ($f + ': 同步标记=' + $ok + ' http=' + $code)
}
$a = curl.exe -s -m 15 -H 'Host: zxjiu.com' 'http://127.0.0.1/api/alliance/products?status=active'
[IO.File]::WriteAllText('C:\tmp8147\al.json', $a)
Write-Host ('API 含竹里清境: ' + ([IO.File]::ReadAllText('C:\tmp8147\al.json') -match '竹里清境'))
Write-Host 'ECS-CHECK-DONE'

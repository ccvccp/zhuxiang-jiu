# ECS 修正: 主图移入 images/products 并复核
if (Test-Path 'C:\www\dist\zx42-classic-front.jpg') {
    Move-Item 'C:\www\dist\zx42-classic-front.jpg' 'C:\www\dist\images\products\zx42-classic-front.jpg' -Force
    Write-Host 'moved from dist root'
}
$ok = Test-Path 'C:\www\dist\images\products\zx42-classic-front.jpg'
Write-Host ('文件存在: ' + $ok)
$img = curl.exe -s -o NUL -w '%{http_code} %{size_download}B' -m 10 -H 'Host: zxjiu.com' 'http://127.0.0.1/images/products/zx42-classic-front.jpg'
Write-Host ('图片: ' + $img)
Write-Host 'ZXCF2-DONE'

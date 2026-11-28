param()
# ECS 商品图内容探针(P2 巡检): images/products 全量 sha256(供 imgpatrol.py 解析)
$dir = 'C:\www\dist\images\products'
if (-not (Test-Path $dir)) { Write-Host 'IMGPROBE_DIR_MISSING'; exit 0 }
Get-ChildItem $dir -File | Where-Object { $_.Extension -match '^\.(jpg|jpeg|png|webp)$' } | ForEach-Object {
    $h = (Get-FileHash $_.FullName -Algorithm SHA256).Hash.ToLower()
    Write-Host "$h  $($_.Name)"
}

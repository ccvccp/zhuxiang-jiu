param()
# 查看 ECS nginx conf 中 server 段与现有 location(只读)
$conf = 'C:\nginx\conf\nginx.conf'
Write-Host ('lines=' + (Get-Content $conf).Count)
Get-Content $conf | Select-String -Pattern 'server\s*\{|server_name|listen|location|proxy_pass|root' | ForEach-Object { Write-Host ("L" + $_.LineNumber + ": " + $_.Line.Trim()) }

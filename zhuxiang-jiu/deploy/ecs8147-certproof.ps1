# [定位旧 cert.pem] nssm 服务工作目录 + 全盘 cert.pem 搜索
$ErrorActionPreference = 'Continue'
Write-Host '===== nssm 服务配置 ====='
$svc = Get-CimInstance Win32_Service -Filter "Name='nginx8147'"
Write-Host ('pathName=' + $svc.PathName)
$reg = Get-ItemProperty 'HKLM:\SYSTEM\CurrentControlSet\Services\nginx8147\Parameters' -ErrorAction SilentlyContinue
Write-Host ('nssm_AppDirectory=' + $reg.AppDirectory)
Write-Host ('nssm_AppParameters=' + $reg.AppParameters)
Write-Host '===== 全盘 cert.pem 搜索 ====='
Get-ChildItem C:\ -Recurse -Filter 'cert.pem' -ErrorAction SilentlyContinue | ForEach-Object {
    Write-Host ('found: ' + $_.FullName + ' size=' + $_.Length + ' mtime=' + $_.LastWriteTime.ToString('yyyy-MM-dd HH:mm'))
}
Write-Host '===== conf 里 ssl_certificate 行 ====='
Select-String -Path C:\nginx\conf\nginx.conf -Pattern 'ssl_certificate' | ForEach-Object { Write-Host ($_.LineNumber.ToString() + ': ' + $_.Line.Trim()) }
Write-Host 'LOCATE-DONE'
# [443 监听诊断] conf listen/ssl 段 + netstat 443 监听 PID + 进程命令行 + hosts
$ErrorActionPreference = 'Continue'
Write-Host '===== conf server 段 ====='
Select-String -Path C:\nginx\conf\nginx.conf -Pattern 'server \{|listen|server_name|ssl_certificate|root ' | ForEach-Object { Write-Host ($_.LineNumber.ToString() + ': ' + $_.Line.Trim()) }
Write-Host '===== netstat 443 ====='
netstat -ano | Select-String ':443 ' | ForEach-Object { Write-Host $_.Line.Trim() }
Write-Host '===== nginx 进程命令行 ====='
Get-CimInstance Win32_Process -Filter "Name='nginx.exe'" | ForEach-Object { Write-Host ('pid=' + $_.ProcessId + ' cmd=' + $_.CommandLine) }
Write-Host '===== hosts zyjiu ====='
Get-Content C:\Windows\System32\drivers\etc\hosts | Select-String 'zyjiu' | ForEach-Object { Write-Host $_.Line }
Write-Host '===== cert.pem 首行时间戳 ====='
Get-Item C:\nginx\cert.pem | ForEach-Object { Write-Host ('cert.pem mtime=' + $_.LastWriteTime.ToString('yyyy-MM-dd HH:mm:ss') + ' size=' + $_.Length) }
Write-Host 'CONF443-DONE'
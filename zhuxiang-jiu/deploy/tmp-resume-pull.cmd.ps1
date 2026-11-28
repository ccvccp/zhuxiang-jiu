Set-Location C:\backend
$py = @'
import os, sys, asyncio
sys.path.insert(0, r'C:\backend')
for line in open(r'C:\backend\.env', encoding='utf-8-sig'):
    line = line.strip()
    if line and not line.startswith('#') and '=' in line:
        k, v = line.split('=', 1)
        os.environ.setdefault(k.strip(), v.strip())
from services.voice83_latency_service import Voice83LatencyService
async def main():
    v = await Voice83LatencyService().events_view()
    rows = v.get("recent", []) if isinstance(v, dict) else v
    for r in rows:
        if str(r.get("ts", "")) >= "2026-10-24T12:45":
            print(r.get("ts"), r.get("type"), r.get("meta"))
asyncio.run(main())
'@
[IO.File]::WriteAllText('C:\backend\scripts\v83_pull8.py', $py, [Text.UTF8Encoding]::new($false))
& C:\Python312\python.exe C:\backend\scripts\v83_pull8.py 2>&1 | Select-Object -Last 30
"--- turn POSTs since 12:45 ---"
Get-Content C:\backend\logs\service-out.log -Tail 300 | Where-Object { $_ -match 'sessions/\d+/(voice|text)' -and $_ -notmatch '127\.0\.0\.1' } | Select-Object -Last 8
"--- agent latest ---"
Get-Content C:\backend\logs\voice-health.json -Raw

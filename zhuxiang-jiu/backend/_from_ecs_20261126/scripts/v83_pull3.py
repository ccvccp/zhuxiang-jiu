import os, sys, asyncio, json
sys.path.insert(0, r'C:\backend')
for line in open(r'C:\backend\.env', encoding='utf-8-sig'):
    line = line.strip()
    if line and not line.startswith('#') and '=' in line:
        k, v = line.split('=', 1)
        os.environ.setdefault(k.strip(), v.strip())
from services.voice83_latency_service import Voice83LatencyService
async def main():
    s = Voice83LatencyService()
    v = await s.events_view()
    rows = v.get("recent", []) if isinstance(v, dict) else v
    for r in rows:
        if str(r.get("ts", "")) >= "2026-10-24T11:3":
            print(r.get("ts"), r.get("type"), r.get("meta"))
asyncio.run(main())
import os, sys, asyncio, json
sys.path.insert(0, r'C:\backend')
for line in open(r'C:\backend\.env', encoding='utf-8-sig'):
    line = line.strip()
    if line and not line.startswith('#') and '=' in line:
        k, v = line.split('=', 1)
        os.environ.setdefault(k.strip(), v.strip())
from services.voice83_latency_service import Voice83LatencyService
async def main():
    try:
        rows = await Voice83LatencyService().recent_events()
        print(json.dumps(rows, ensure_ascii=False, indent=1))
    except Exception as e:
        print('recent_events err:', e)
        for m in ('events_view', 'list_events', 'recent'):
            if hasattr(Voice83LatencyService(), m):
                print('has attr:', m)
asyncio.run(main())
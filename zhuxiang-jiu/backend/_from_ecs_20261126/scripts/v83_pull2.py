import os, sys, asyncio, json, inspect
sys.path.insert(0, r'C:\backend')
for line in open(r'C:\backend\.env', encoding='utf-8-sig'):
    line = line.strip()
    if line and not line.startswith('#') and '=' in line:
        k, v = line.split('=', 1)
        os.environ.setdefault(k.strip(), v.strip())
from services.voice83_latency_service import Voice83LatencyService
async def main():
    s = Voice83LatencyService()
    print('sig:', inspect.signature(s.events_view))
    try:
        rows = await s.events_view()
        print(json.dumps(rows, ensure_ascii=False, indent=1))
    except Exception as e:
        print('view err:', type(e).__name__, e)
asyncio.run(main())
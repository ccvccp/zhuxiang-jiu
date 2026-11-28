import os, sys, asyncio
sys.path.insert(0, r'C:\backend')
for line in open(r'C:\backend\.env', encoding='utf-8-sig'):
    line = line.strip()
    if line and not line.startswith('#') and '=' in line:
        k, v = line.split('=', 1)
        os.environ.setdefault(k.strip(), v.strip())
from services.asr_stream_service import AsrStreamSession
async def main():
    s = AsrStreamSession(lambda m: print('MSG', m))
    ok = await s.start(['xiao zhu xiao zhu'])
    print('ASR-START:', 'OK' if ok else 'FAIL')
    try:
        await s.close()
    except Exception as e:
        print('close:', e)
asyncio.run(main())
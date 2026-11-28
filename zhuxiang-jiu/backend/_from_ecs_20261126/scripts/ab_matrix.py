import os, sys, asyncio, wave
sys.path.insert(0, r'C:\backend')
for line in open(r'C:\backend\.env', encoding='utf-8-sig'):
    line = line.strip()
    if line and not line.startswith('#') and '=' in line:
        k, v = line.split('=', 1)
        os.environ.setdefault(k.strip(), v.strip())
from services.asr_stream_service import AsrStreamSession
w = wave.open(r'C:\tmp\asr_ab_test.wav', 'rb'); frames = w.readframes(w.getnframes()); w.close()

async def run(name, hot):
    parts = []
    s = AsrStreamSession(lambda m: parts.append(str(m.get('text') or '')))
    ok = await s.start(hot)
    if not ok:
        print(f'{name}: start FAIL'); return
    for i in range(0, len(frames), 6400):
        await s.feed(frames[i:i+6400])
        await asyncio.sleep(0.20)
    fin = await s.finish()
    print(f'{name}: FINAL={fin!r} partials={[p for p in parts if p][:6]}')
    await s.close()

async def main():
    await run('no-hotwords   ', [])
    await run('wake-words    ', ['xiao zhu xiao zhu'])
asyncio.run(main())
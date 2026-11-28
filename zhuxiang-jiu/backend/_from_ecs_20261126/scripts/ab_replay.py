import os, sys, asyncio, wave
sys.path.insert(0, r'C:\backend')
for line in open(r'C:\backend\.env', encoding='utf-8-sig'):
    line = line.strip()
    if line and not line.startswith('#') and '=' in line:
        k, v = line.split('=', 1)
        os.environ.setdefault(k.strip(), v.strip())
from services.asr_stream_service import AsrStreamSession
SRC = r'C:\tmp\asr_ab_test.wav'
w = wave.open(SRC, 'rb'); n = w.getnframes(); frames = w.readframes(n); w.close()
print(f'src: {n/16000:.1f}s {len(frames)}B')
parts = []
async def main():
    s = AsrStreamSession(lambda m: parts.append(str(m.get('text') or '')))
    ok = await s.start(['xiao zhu xiao zhu'])
    print('start:', ok)
    if ok:
        for i in range(0, len(frames), 6400):
            await s.feed(frames[i:i+6400])
            await asyncio.sleep(0.18)
        fin = await s.finish()
        print('FINAL:', repr(fin))
        print('PARTIALS:', [p for p in parts if p][:8])
    await s.close()
asyncio.run(main())
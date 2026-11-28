import os, sys, asyncio, json, wave
sys.path.insert(0, r'C:\backend')
for line in open(r'C:\backend\.env', encoding='utf-8-sig'):
    line = line.strip()
    if line and not line.startswith('#') and '=' in line:
        k, v = line.split('=', 1)
        os.environ.setdefault(k.strip(), v.strip())
import websockets
from core.auth import create_token
w = wave.open(r'C:\tmp\asr_ab_test.wav', 'rb'); frames = w.readframes(w.getnframes()); w.close()

async def main():
    tok = create_token(3, 'member', 'access')
    async with websockets.connect('ws://127.0.0.1:8000/api/xiaozhu/ws/asr', max_size=2**22) as ws:
        await ws.send(json.dumps({'type': 'auth', 'token': tok, 'ver': '2'}))
        r1 = json.loads(await asyncio.wait_for(ws.recv(), 10))
        print('armed:', r1.get('type'))
        await ws.send(json.dumps({'type': 'arm'}))
        got = []
        ready = False
        async def reader():
            nonlocal ready
            try:
                while True:
                    m = json.loads(await asyncio.wait_for(ws.recv(), 25))
                    got.append(m)
                    if m.get('type') == 'ready':
                        ready = True
            except Exception:
                pass
        rt = asyncio.create_task(reader())
        for _ in range(50):
            if ready:
                break
            await asyncio.sleep(0.1)
        print('ready:', ready)
        if ready:
            for i in range(0, len(frames), 6400):
                await ws.send(frames[i:i+6400])
                await asyncio.sleep(0.20)
            await ws.send(json.dumps({'type': 'finish'}))
            await asyncio.sleep(4)
        rt.cancel()
        parts = [str(m.get('text') or '') for m in got if m.get('type') == 'partial']
        fins = [m for m in got if m.get('type') == 'final']
        errs = [m for m in got if m.get('type') == 'error']
        print('PARTIALS:', parts[:10])
        print('FINAL:', [f.get('text') for f in fins])
        print('ERRORS:', [e.get('error') for e in errs])
asyncio.run(main())
import os, sys, asyncio, json
sys.path.insert(0, r'C:\backend')
for line in open(r'C:\backend\.env', encoding='utf-8-sig'):
    line = line.strip()
    if line and not line.startswith('#') and '=' in line:
        k, v = line.split('=', 1)
        os.environ.setdefault(k.strip(), v.strip())
import websockets
from core.auth import create_token
tok = create_token(3, 'member', 'access')
async def main():
    async with websockets.connect('ws://127.0.0.1:8000/api/xiaozhu/ws/asr') as ws:
        await ws.send(json.dumps({'type': 'auth', 'token': tok, 'ver': '2'}))
        r1 = json.loads(await asyncio.wait_for(ws.recv(), 10))
        print('STEP1-armed:', r1.get('type'))
        await ws.send(json.dumps({'type': 'arm'}))
        r2 = json.loads(await asyncio.wait_for(ws.recv(), 20))
        print('STEP2:', r2.get('type'), r2.get('error', ''))
asyncio.run(main())
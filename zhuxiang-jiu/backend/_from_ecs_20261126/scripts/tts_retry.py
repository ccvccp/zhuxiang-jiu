import os, sys, traceback
sys.path.insert(0, r'C:\backend')
for line in open(r'C:\backend\.env', encoding='utf-8-sig'):
    line = line.strip()
    if line and not line.startswith('#') and '=' in line:
        k, v = line.split('=', 1)
        os.environ.setdefault(k.strip(), v.strip())
from services.llm_client import provider_client
for i in range(3):
    try:
        wav = provider_client.synthesize_mp3('你好，我是小竹。', 1.0, None)
        print(i, 'synth:', 'OK' if wav else 'None', len(wav) if wav else 0)
        if wav:
            break
    except Exception:
        traceback.print_exc()
import os, sys
sys.path.insert(0, r'C:\backend')
for line in open(r'C:\backend\.env', encoding='utf-8-sig'):
    line = line.strip()
    if line and not line.startswith('#') and '=' in line:
        k, v = line.split('=', 1)
        os.environ.setdefault(k.strip(), v.strip())
from services.llm_client import provider_client
wav = provider_client.synthesize_mp3('你好，我是小竹。', 1.0, None)
print('synth result:', 'OK' if wav else 'None', 'bytes:', len(wav) if wav else 0)
if wav:
    print('head:', wav[:12])
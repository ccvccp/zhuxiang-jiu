import os, sys, json, time, subprocess, re
sys.path.insert(0, r'C:\backend')
for line in open(r'C:\backend\.env', encoding='utf-8-sig'):
    line = line.strip()
    if line and not line.startswith('#') and '=' in line:
        k, v = line.split('=', 1)
        os.environ.setdefault(k.strip(), v.strip())
import http.client
from core.auth import create_token
out = subprocess.run(["reg", "query", r"HKLM\SYSTEM\CurrentControlSet\Services\backend8147\Parameters", "/v", "AppEnvironmentExtra"], capture_output=True, text=True).stdout
sec = re.search(r"JWT_SECRET=([0-9A-Fa-f]{16,})", out).group(1)
tok = create_token(3, "member", "access", secret=sec)

def req(method, path, body=None):
    c = http.client.HTTPConnection("127.0.0.1", 8000, timeout=90)
    hdr = {"Authorization": "Bearer " + tok, "Content-Type": "application/json",
           "X-Member-Id": "3"}
    t0 = time.time()
    c.request(method, path, body=json.dumps(body) if body else None, headers=hdr)
    r = c.getresponse()
    data = r.read()
    dt = time.time() - t0
    c.close()
    return r.status, dt, data

st, dt, d = req("POST", "/api/xiaozhu/sessions", {"channel": "voice"})
j = json.loads(d)
sid = (j.get("data") or j).get("sessionId") or (j.get("data") or j).get("id")
print("session:", st, sid)
st2, dt2, d2 = req("POST", f"/api/xiaozhu/sessions/{sid}/voice",
                   {"textTranscript": "小竹，来一瓶42度的竹香酒", "filename": "a.wav",
                    "durationSec": 3.0, "wake": 1})
print("voice turn:", st2, f"{dt2:.1f}s")
print("reply:", d2[:400].decode('utf-8', 'replace'))
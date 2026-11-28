#!/bin/bash
cd /var/www/zxjiu/dist/js
echo "grep -a k1f0c2a9: $(grep -ac 'k1f0c2a9' app.b984e24b.js)"
echo "grep -a k2e1d3b0: $(grep -ac 'k2e1d3b0' app.b984e24b.js)"
echo "grep -a 旧名: $(grep -ac '0ad2fc19\|de40aaca' app.b984e24b.js)"
echo "grep file类型: $(file app.b984e24b.js)"
python3 <<'PY'
s = open('/var/www/zxjiu/dist/js/app.b984e24b.js', encoding='utf-8', errors='ignore').read()
print('py k1f0c2a9:', s.count('k1f0c2a9'))
print('py k2e1d3b0:', s.count('k2e1d3b0'))
print('py 0ad2fc19:', s.count('0ad2fc19'))
import re
m = re.findall(r'"common"[^}]{0,40}', s)[:3]
print('common映射片段:', m)
PY

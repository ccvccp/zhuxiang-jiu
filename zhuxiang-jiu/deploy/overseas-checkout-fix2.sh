#!/bin/bash
# 修正: 删除误追加块, 将 no-cache location 插入 server 块内
set -e
CONF=/etc/nginx/conf.d/zxjiu.conf
# 1) 删除误追加的顶层块(从注释行到两个 location 结束)
python3 - "$CONF" <<'PY'
import sys, re
p = sys.argv[1]
s = open(p, encoding='utf-8').read()
# 删除: 空行+注释行+两个 location 块(误加在顶层)
s2 = re.sub(r'\n# \[2026-10-19\] 结算mock修复chunk破缓存\(bundle热修\)\nlocation = /js/common\.0ad2fc19\.js \{[^}]*\}\nlocation = /js/common\.de40aaca\.js \{[^}]*\}\n*', '\n', s)
open(p, 'w', encoding='utf-8').write(s2)
print('removed:', len(s) - len(s2), 'chars')
PY
# 2) 找到 server 块(含 listen/server_name), 在其内第一个 location 前插入
python3 - "$CONF" <<'PY'
import sys
p = sys.argv[1]
s = open(p, encoding='utf-8').read()
ins = '''
    # [2026-10-19] 结算mock修复chunk破缓存(bundle热修)
    location = /js/common.0ad2fc19.js { add_header Cache-Control "no-cache, must-revalidate"; }
    location = /js/common.de40aaca.js { add_header Cache-Control "no-cache, must-revalidate"; }
'''
# 在第一个 "location" 出现处(位于 server 块内)之前插入
i = s.find('location')
assert i > 0, 'no location found'
open(p, 'w', encoding='utf-8').write(s[:i] + ins.lstrip('\n') + '\n    ' + s[i:])
print('inserted before first location @', i)
PY
nginx -t && nginx -s reload && echo RELOAD-OK
sleep 1
curl -skI https://zyjiu.com/js/common.0ad2fc19.js 2>/dev/null | grep -i 'cache-control' | head -1
curl -skI https://zyjiu.com/js/common.de40aaca.js 2>/dev/null | grep -i 'cache-control' | head -1

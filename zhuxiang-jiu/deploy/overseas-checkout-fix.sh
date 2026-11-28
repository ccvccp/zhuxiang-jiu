#!/bin/bash
# 海外: 结算 mock 商品兜底(bundle 替换) + 两个 common chunk 破缓存
set -e
cd /var/www/zxjiu/dist/js
OLD='){t.n=1;break}throw new Error("商品不存在: "+e.id);case 1:'
NEW='){t.n=1;break}n={id:e.id,stock:9999};case 1:'
for f in common.0ad2fc19.js common.de40aaca.js; do
  cp "$f" "/tmp/$f.bak-notfound"
  if grep -qF "$OLD" "$f"; then
    sed -i "s|){t.n=1;break}throw new Error(\"商品不存在: \"+e.id);case 1:|){t.n=1;break}n={id:e.id,stock:9999};case 1:|" "$f"
    echo "$f: 替换后含兜底=$(/usr/bin/grep -c 'stock:9999' $f || true) 残留throw=$(grep -cF "$OLD" $f || true)"
  else
    echo "$f: 目标串未命中!"
  fi
done

# nginx: 精确 location 让两个 chunk 走 no-cache(破 30 天 immutable)
CONF=/etc/nginx/conf.d/zxjiu.conf
ls $CONF 2>/dev/null || CONF=$(grep -rl 'zxjiu\|/var/www/zxjiu' /etc/nginx/conf.d/ /etc/nginx/sites-enabled/ 2>/dev/null | head -1)
echo "conf: $CONF"
cp "$CONF" "/tmp/nginx.bak-$ (date +%H%M)" 2>/dev/null || cp "$CONF" /tmp/nginx-notfound.bak
grep -q 'common.0ad2fc19.js' "$CONF" || cat >> "$CONF" <<'EOF'

# [2026-10-19] 结算mock修复chunk破缓存(bundle热修)
location = /js/common.0ad2fc19.js { add_header Cache-Control "no-cache, must-revalidate"; }
location = /js/common.de40aaca.js { add_header Cache-Control "no-cache, must-revalidate"; }
EOF
nginx -t && nginx -s reload && echo 'nginx reloaded'
sleep 1
curl -sk -o /dev/null -w 'chunk1: %{http_code}\n' https://zyjiu.com/js/common.0ad2fc19.js
curl -skI https://zyjiu.com/js/common.0ad2fc19.js 2>/dev/null | grep -i 'cache-control' | head -1

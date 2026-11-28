#!/bin/bash
cd /var/www/zxjiu/dist/js
echo '--- 服务器 app.js 特征:'
grep -c 'k1f0c2a9' app.b984e24b.js || true
grep -c '0ad2fc19' app.b984e24b.js || true
md5sum app.b984e24b.js
echo '--- 本机经 nginx(带Host) 取 app.js:'
curl -s -H 'Host: zyjiu.com' http://127.0.0.1/js/app.b984e24b.js?v=co20261019 -o /tmp/app_via_nginx.js
md5sum /tmp/app_via_nginx.js
grep -c 'k1f0c2a9' /tmp/app_via_nginx.js || true
echo '--- https 公网自取:'
curl -sk https://127.0.0.1/js/app.b984e24b.js -o /tmp/app_via_tls.js -H 'Host: zyjiu.com'
md5sum /tmp/app_via_tls.js
grep -c 'k1f0c2a9' /tmp/app_via_tls.js || true
echo '--- nginx 响应头(是否命中缓存/代理):'
curl -skI -H 'Host: zyjiu.com' 'https://127.0.0.1/js/app.b984e24b.js?v=co20261019' | head -12

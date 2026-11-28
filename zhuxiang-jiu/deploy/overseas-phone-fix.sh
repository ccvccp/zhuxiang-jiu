#!/bin/bash
# 商城SPA客服号占位替换: 400-888-XXXX -> 4009025669 + app.html 引用破缓存
set -e
cd /var/www/zxjiu/dist
cp js/app.b984e24b.js /tmp/app.b984e24b.js.bak-phone
cp js/app.b1018f82.js /tmp/app.b1018f82.js.bak-phone 2>/dev/null || true
sed -i 's/400-888-XXXX/4009025669/g' js/app.b984e24b.js js/app.b1018f82.js
sed -i 's|/js/app.b984e24b.js|/js/app.b984e24b.js?v=ph20261019|' app.html
echo '--- js 残留占位(应为空):'
grep -l '400-888-XXXX' js/*.js || echo 'NONE'
echo '--- js 新号:'
grep -c '4009025669' js/app.b984e24b.js js/app.b1018f82.js
echo '--- app.html 引用:'
grep -o 'app.b984e24b.js?v=[a-z0-9]*' app.html

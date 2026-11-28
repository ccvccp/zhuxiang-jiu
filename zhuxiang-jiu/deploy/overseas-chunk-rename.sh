#!/bin/bash
# 海外: common chunk 换名破缓存(immutable 已缓存副本 30 天不回源,
# no-cache 头对旧副本无效 -> 复制新文件名+bundle 引用改新名+app.html v升位)
set -e
cd /var/www/zxjiu/dist/js
cp common.0ad2fc19.js common.k1f0c2a9.js
cp common.de40aaca.js common.k2e1d3b0.js
sed -i 's/0ad2fc19/k1f0c2a9/g; s/de40aaca/k2e1d3b0/g' app.b984e24b.js
echo 'app.js 旧名残留: ' $(grep -c '0ad2fc19\|de40aaca' app.b984e24b.js || true)
echo 'app.js 新名引用: ' $(grep -c 'k1f0c2a9\|k2e1d3b0' app.b984e24b.js)
cd /var/www/zxjiu/dist
sed -i 's|app.b984e24b.js?v=ph20261019|app.b984e24b.js?v=co20261019|' app.html
echo 'app.html v引用: ' $(grep -o 'b984e24b.js?v=[a-z0-9]*' app.html)
echo '新chunk含兜底: ' $(grep -c 'stock:9999' js/common.k1f0c2a9.js) $(grep -c 'stock:9999' js/common.k2e1d3b0.js)
curl -sk -o /dev/null -w '新chunk1: %{http_code} %{size_download}B\n' https://zyjiu.com/js/common.k1f0c2a9.js
curl -sk -o /dev/null -w '新chunk2: %{http_code} %{size_download}B\n' https://zyjiu.com/js/common.k2e1d3b0.js

#!/bin/bash
cd /var/www/zxjiu/dist/js
echo '--- 含占位号的 js:'
grep -l '400-888-XXXX' *.js
echo '--- 出现次数:'
grep -c '400-888-XXXX' app.b984e24b.js 2>/dev/null || true

#!/bin/bash
cd /var/www/zxjiu/dist/js
echo '--- 引用 0ad2fc19 的文件(排除自身):'
for f in *.js; do
  [ "$f" = "common.0ad2fc19.js" ] && continue
  if grep -aq '0ad2fc19' "$f" 2>/dev/null; then
    echo "$f  引用数: $(grep -aoc '0ad2fc19' "$f" 2>/dev/null || grep -ac '0ad2fc19' "$f")"
  fi
done

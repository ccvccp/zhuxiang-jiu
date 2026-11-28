#!/bin/bash
# 定位 bundle 中"商品不存在"分支
cd /var/www/zxjiu/dist/js
for f in *.js; do
  if grep -q '商品不存在' "$f" 2>/dev/null; then
    echo "FILE: $f"
    grep -o '.\{0,120\}商品不存在.\{0,60\}' "$f" | head -4
  fi
done

#!/bin/bash
cd /var/www/zxjiu/dist/css
echo '--- heroImg 所在文件与规则:'
for f in *.css; do grep -l 'heroImg' "$f" 2>/dev/null; done
grep -ho '.\{0,40\}heroImg.\{0,200\}' *.css | head -4
echo '--- heroBox 规则:'
grep -ho '.\{0,20\}heroBox.\{0,220\}' *.css | head -3
echo '--- detail 页 css module hash 前缀(找 product-detail module):'
grep -ho 'product-detail-module__[a-zA-Z]*' *.css | sort -u | head -8

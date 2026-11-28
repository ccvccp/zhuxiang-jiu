#!/bin/bash
echo '--- nginx images/open_file_cache 配置:'
grep -rn 'open_file_cache\|images' /etc/nginx/nginx.conf /etc/nginx/conf.d/*.conf 2>/dev/null | grep -v '#' | head -15
echo '--- reload nginx(清 open_file_cache):'
nginx -s reload && sleep 1
curl -s -o /dev/null -w 'img after reload: %{http_code} %{size_download}B\n' http://127.0.0.1/images/products/zx42-classic-front.jpg

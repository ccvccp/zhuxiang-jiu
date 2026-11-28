#!/bin/bash
# 海外 nginx 挂 /api/visual/(续: conf 定位修正)
set -e
CONF=$(grep -rl 'server_name' /etc/nginx/ --include='*.conf' 2>/dev/null | head -1)
echo "CONF=$CONF"
cp "$CONF" "$CONF.bak-visual"
if ! grep -q '/api/visual/' "$CONF"; then
  sed -i 's|location ^~ /js/|location ^~ /api/visual/ { proxy_pass http://127.0.0.1:8200; proxy_set_header Host $host; proxy_read_timeout 60s; client_max_body_size 16m; }\n        location ^~ /js/|g' "$CONF"
  echo NGINX-CONF-INSERTED
else
  echo NGINX-CONF-ALREADY
fi
nginx -t
systemctl reload nginx
sleep 2
echo "api: $(curl -s -m 10 http://127.0.0.1/api/visual/healthz)"
echo "page: $(curl -s -o /dev/null -w '%{http_code}' -m 10 -H 'Host: zyjiu.com' http://127.0.0.1/visual.html)"
echo OVERSEAS-NGINX-VISUAL-DONE

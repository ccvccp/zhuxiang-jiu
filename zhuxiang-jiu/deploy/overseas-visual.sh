#!/bin/bash
# 海外拍照识别服务部署(20261020): pip PIL -> /opt/visual -> systemd -> nginx
set -e
pip3 install -q pillow 2>/dev/null || pip3 install -q --break-system-packages pillow
python3 -c 'import PIL; print("PIL", PIL.__version__)'

mkdir -p /opt/visual/visual_agent
cp /tmp/vs_pkg/visual_server.py /opt/visual/
cp /tmp/vs_pkg/visual_agent/perception.py /tmp/vs_pkg/visual_agent/fingerprint.py /opt/visual/visual_agent/
cp /tmp/vs_pkg/visual_agent/product_fingerprints.json /opt/visual/visual_agent/
cp /tmp/vs_pkg/visual.html /var/www/zxjiu/dist/visual.html
ls -la /opt/visual /opt/visual/visual_agent

cat > /etc/systemd/system/visual-search.service <<'EOF'
[Unit]
Description=Visual Search (photo-to-product)
After=network.target

[Service]
Environment=VISUAL_PORT=8200
Environment=VISUAL_PKG_DIR=/opt/visual
WorkingDirectory=/opt/visual
ExecStart=/usr/bin/python3 /opt/visual/visual_server.py
Restart=always
RestartSec=3

[Install]
WantedBy=multi-user.target
EOF
systemctl daemon-reload
systemctl enable --now visual-search
sleep 3
systemctl is-active visual-search
curl -s -m 8 http://127.0.0.1:8200/healthz && echo

# nginx: 双 server(80/443) 幂等插入 /api/visual/ 反代
CONF=/etc/nginx/sites-enabled/zxjiu.conf
[ -f "$CONF" ] || CONF=$(grep -rl 'server_name' /etc/nginx/sites-enabled/ | head -1)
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
echo OVERSEAS-VISUAL-DONE

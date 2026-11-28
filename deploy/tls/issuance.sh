#!/usr/bin/env bash
# code 68-1  issuance.sh —— Let's Encrypt 证书签发与自动续期（WSL2 内 certbot）
# 依据: 方案 V9.0 第六十八章代码 68-1；ICP 备案已通过，正式域名 hive.zxjiu.com
set -euo pipefail

DOMAIN="${DOMAIN:-hive.zxjiu.com}"
EMAIL="${EMAIL:-ops@zxjiu.com}"
WEBROOT="/var/www/acme"

# 1) 首次签发：HTTP-01（80 端口可通时最省事）
sudo certbot certonly --webroot -w "$WEBROOT" -d "$DOMAIN" \
  --email "$EMAIL" --agree-tos --no-eff-email --keep-until-expiring

# 2) 证书路径（nginx 引用）
echo "cert: /etc/letsencrypt/live/$DOMAIN/fullchain.pem"
echo "key : /etc/letsencrypt/live/$DOMAIN/privkey.pem"

# 3) 续期钩子：续期成功后重载 nginx，避免“证书更新但进程未加载”
sudo tee /etc/letsencrypt/renewal-hooks/deploy/reload-nginx.sh >/dev/null <<'HOOK'
#!/usr/bin/env bash
nginx -t && nginx -s reload
HOOK
sudo chmod +x /etc/letsencrypt/renewal-hooks/deploy/reload-nginx.sh

# 4) 定时续期（每日两次，certbot 自带随机延迟，实际到期前 30 天才续）
( crontab -l 2>/dev/null; echo "17 3,15 * * * certbot renew --quiet" ) | crontab -

# 5) 到期巡检（写入监控，<30 天告警）
sudo tee /opt/dsh/bin/cert_check.sh >/dev/null <<CHECK
#!/usr/bin/env bash
end=\$(openssl x509 -enddate -noout -in /etc/letsencrypt/live/$DOMAIN/fullchain.pem | cut -d= -f2)
days=\$(( ( \$(date -d "\$end" +%s) - \$(date +%s) ) / 86400 ))
echo "cert_expire_days \$days"
[ "\$days" -lt 30 ] && echo "ALERT cert expires in \$days days"
CHECK
sudo chmod +x /opt/dsh/bin/cert_check.sh

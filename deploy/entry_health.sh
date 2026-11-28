#!/usr/bin/env bash
# code 72-1  entry_health.sh —— 入口四方巡检（证书 / MCP / 站点回连 / 契约积压）
# 依据: 方案 V9.0 第七十二章代码 72-1 与表 72-1（W1 验收）；在平台 ECS(WSL2) 内运行
# 用法: DOMAIN=hive.zxjiu.com SITE=8.147.66.237 PG_DSN=... ./entry_health.sh
set -uo pipefail

DOMAIN="${DOMAIN:-hive.zxjiu.com}"
SITE="${SITE:-8.147.66.237}"
PG_DSN="${PG_DSN:-}"
PUSHGATEWAY="${PUSHGATEWAY:-http://127.0.0.1:9091}"
FAIL=0

_push() {
  curl -s --data-binary @- "$PUSHGATEWAY/metrics/job/entry" >/dev/null || true
}

# 1) 证书剩余天数（<30 天告警）
end=$(echo | openssl s_client -servername "$DOMAIN" -connect "$DOMAIN:443" 2>/dev/null \
      | openssl x509 -noout -enddate 2>/dev/null | cut -d= -f2)
if [ -n "${end:-}" ]; then
  days=$(( ( $(date -d "$end" +%s) - $(date +%s) ) / 86400 ))
  echo "cert_expire_days{days=\"$days\"} 1" | _push
  echo "cert_expire_days=$days"
  [ "$days" -lt 30 ] && { echo "ALERT cert expires in $days days"; FAIL=1; }
else
  echo "ALERT 证书读取失败: $DOMAIN:443"
  FAIL=1
fi

# 2) 入口可用性（MCP 端点返回 401/200 都算链路通，5xx/超时算故障）
code=$(curl -s -o /dev/null -w "%{http_code}" --max-time 5 "https://$DOMAIN/mcp" || echo 000)
echo "mcp_probe{code=\"$code\"} 1" | _push
echo "mcp_probe=$code"
case "$code" in
  200|401|403) ;;
  *) echo "ALERT mcp probe failed: $code"; FAIL=1 ;;
esac

# 3) 站点回调连通性（TCP 443；失败即告警，提示检查白名单/证书）
if timeout 5 bash -c "</dev/tcp/$SITE/443" 2>/dev/null; then
  echo "site_callback_ok 1" | _push
  echo "site_callback_ok=1"
else
  echo "site_callback_ok 0" | _push
  echo "ALERT site callback unreachable: $SITE:443"
  FAIL=1
fi

# 4) 契约积压（queued 超过 20 说明执行侧异常）
if [ -n "$PG_DSN" ]; then
  queued=$(psql "$PG_DSN" -tAc "SELECT count(*) FROM blackboard WHERE status='queued'" 2>/dev/null || echo "")
  if [ -n "$queued" ]; then
    echo "contracts_queued $queued" | _push
    echo "contracts_queued=$queued"
    [ "$queued" -gt 20 ] && { echo "ALERT queued contracts=$queued"; FAIL=1; }
  else
    echo "WARN psql 查询失败，跳过契约积压检查"
  fi
else
  echo "WARN PG_DSN 未设置，跳过契约积压检查"
fi

exit "$FAIL"

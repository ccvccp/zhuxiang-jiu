#!/usr/bin/env bash
# ============================================================
# deploy-zxjiu.sh · zxjiu.com 服务器端一键部署脚本 (v2)
# ============================================================
# 用途: 在服务器上执行, 自动完成部署(产物就位 → 原子切换 → nginx
#       配置 → 重载 → HTTPS 证书), 与 deploy/nginx-zxjiu.conf 配套
#
# v2 变更(2026-11-21, 对齐 V7.2 第8章/附录F 与"备份先于写入"硬规则):
#   - 产物解压到 releases/<时间戳>/, 旧版本完整留存(备份先行)
#   - dist 改为符号链接, ln+mv -T 原子切换, 发布无中间态
#   - nginx 语法检查失败自动回滚上一版
#   - 新增 --rollback: 手动切回上一版(目标 ≤60s)
#   - 保留最近 5 个 release, 当前版与回滚目标永不删除
#   - nginx root /var/www/zxjiu/dist 不变(nginx 原生跟随符号链接)
#
# 用法:
#   1. 本机(Windows)运行 package-zxjiu.ps1 生成 zxjiu-deploy.tar.gz
#   2. 上传到服务器任意目录(如 /tmp)
#   3. 服务器执行: bash deploy-zxjiu.sh /tmp/zxjiu-deploy.tar.gz
#      (可加 --certbot 一并签发 HTTPS 证书)
#   回滚: bash deploy-zxjiu.sh --rollback
#
# 幂等性: 可重复执行(每次生成新 release, 配置强制链接)
set -euo pipefail

WEB_ROOT="/var/www/zxjiu"
RELEASES="${WEB_ROOT}/releases"
KEEP=5
NGINX_CONF_SRC="nginx-zxjiu.conf"

ARCHIVE=""
RUN_CERTBOT=""
DO_ROLLBACK=0
for arg in "$@"; do
  case "${arg}" in
    --rollback) DO_ROLLBACK=1 ;;
    --certbot)  RUN_CERTBOT="--certbot" ;;
    *)          ARCHIVE="${arg}" ;;
  esac
done

# ---- 原子切换 dist 符号链接指向 $1 ----
switch_to() {
  local target="$1"
  sudo test -d "${target}" || { echo "[FAIL] 切换目标不存在: ${target}"; exit 1; }
  sudo ln -sfn "${target}" "${WEB_ROOT}/dist.new"
  sudo mv -T "${WEB_ROOT}/dist.new" "${WEB_ROOT}/dist"
}

# ---- 回滚到 .previous 记录的上一版 ----
do_rollback() {
  local prev cur
  prev="$(sudo cat "${RELEASES}/.previous" 2>/dev/null || true)"
  if [ -z "${prev}" ] || ! sudo test -d "${prev}"; then
    echo "[FAIL] 无可回滚的上一版本(.previous 缺失或目录不存在)"; exit 1
  fi
  cur="$(readlink -f "${WEB_ROOT}/dist" 2>/dev/null || true)"
  switch_to "${prev}"
  printf '%s\n' "${cur}" | sudo tee "${RELEASES}/.previous" >/dev/null
  sudo nginx -t
  sudo systemctl reload nginx
  echo "已回滚到: ${prev}"
  echo "验证: curl -sI http://127.0.0.1/"
}

if [ "${DO_ROLLBACK}" = "1" ]; then
  do_rollback
  exit 0
fi

[ -n "${ARCHIVE}" ] || { echo "用法: bash deploy-zxjiu.sh <zxjiu-deploy.tar.gz> [--certbot] | --rollback"; exit 1; }

TS="$(date +%Y%m%d%H%M%S)"
REL="${RELEASES}/${TS}"

echo "==> [1/5] 解压产物到 ${REL}(新版本独立目录, 不动现网)"
sudo mkdir -p "${REL}"
sudo tar -xzf "${ARCHIVE}" -C "${REL}"
# 压缩包内为 dist/ 目录结构, 校验关键文件(失败则现网不受任何影响)
sudo test -f "${REL}/dist/index.html" || {
  echo "[FAIL] ${REL}/dist/index.html 不存在, 请检查压缩包结构"; exit 1; }
echo "    产物就位: $(sudo du -sh "${REL}/dist" | cut -f1)"

echo "==> [2/5] 备份先行: 记录上一版指针, 原子切换 dist"
if [ -e "${WEB_ROOT}/dist" ] || [ -L "${WEB_ROOT}/dist" ]; then
  if [ -L "${WEB_ROOT}/dist" ]; then
    readlink -f "${WEB_ROOT}/dist" | sudo tee "${RELEASES}/.previous" >/dev/null
  else
    # 遗留真实目录(v1 覆盖式部署产物): 整体移入 releases 作为可回滚备份
    sudo mkdir -p "${RELEASES}/legacy-${TS}"
    sudo mv "${WEB_ROOT}/dist" "${RELEASES}/legacy-${TS}/dist"
    printf '%s\n' "${RELEASES}/legacy-${TS}/dist" | sudo tee "${RELEASES}/.previous" >/dev/null
    echo "    遗留 dist 目录已备份为 legacy-${TS}"
  fi
fi
switch_to "${REL}/dist"
echo "    dist -> ${REL}/dist"

echo "==> [3/5] 安装 nginx 站点配置"
# 幂等保护: 服务器现配置若已被 certbot 改造(含 443 块), 覆盖会灭掉 HTTPS——
# 此时跳过配置覆盖, 仅更新产物(dist); 首次部署(无配置)才安装 HTTP 模板
CONF_PATH="/etc/nginx/conf.d/zxjiu.conf"
[ -d /etc/nginx/sites-available ] && CONF_PATH="/etc/nginx/sites-available/zxjiu.conf"
if [ -f "${CONF_PATH}" ] && grep -q "managed by Certbot" "${CONF_PATH}"; then
  echo "    检测到 certbot 已管理的 HTTPS 配置, 跳过覆盖(保留 443/证书)"
else
  if [ -d /etc/nginx/sites-available ]; then
    # Debian/Ubuntu 标准布局
    sudo install -m 644 "${REL}/${NGINX_CONF_SRC}" /etc/nginx/sites-available/zxjiu.conf
    sudo ln -sf /etc/nginx/sites-available/zxjiu.conf /etc/nginx/sites-enabled/zxjiu.conf
  else
    # RHEL/CentOS 布局(单一 conf.d)
    sudo install -m 644 "${REL}/${NGINX_CONF_SRC}" /etc/nginx/conf.d/zxjiu.conf
  fi
fi

echo "==> [4/5] nginx 语法检查并重载(失败自动回滚)"
if ! sudo nginx -t; then
  echo "[FAIL] nginx 语法检查失败, 自动回滚上一版"
  do_rollback
  exit 1
fi
sudo systemctl reload nginx
echo "    http://<服务器IP> 已可访问(域名解析生效后即 http://zxjiu.com)"

if [ "${RUN_CERTBOT}" = "--certbot" ]; then
  echo "==> [5/5] 签发 HTTPS 证书(certbot)"
  # 前提: DNS A 记录已指向本服务器公网 IP
  sudo certbot --nginx -d zxjiu.com -d www.zxjiu.com --non-interactive --agree-tos
  echo "    https://zxjiu.com 已就绪(certbot 自动续期已注册)"
else
  echo "==> [5/5] 跳过 HTTPS(需要时加 --certbot 参数)"
  echo "    注意: 小程序 API 域名要求 https, 上线前必须执行 certbot"
fi

# ---- 清理: 保留最近 KEEP 个 release; 当前版与 .previous 目标永不删除 ----
CUR="$(readlink -f "${WEB_ROOT}/dist")"
PREV="$(sudo cat "${RELEASES}/.previous" 2>/dev/null || true)"
mapfile -t ALL < <(sudo find "${RELEASES}" -mindepth 1 -maxdepth 1 -type d | sort)
TOTAL="${#ALL[@]}"
if [ "${TOTAL}" -gt "${KEEP}" ]; then
  REMOVE=$((TOTAL - KEEP))
  for d in "${ALL[@]}"; do
    [ "${REMOVE}" -le 0 ] && break
    case "${d}" in
      "${CUR}"|"${PREV}"|*/dist) continue ;;
    esac
    sudo rm -rf "${d}"
    REMOVE=$((REMOVE - 1))
    echo "    清理旧版本: ${d}"
  done
fi

echo ""
echo "部署完成。验证命令:"
echo "  curl -sI http://127.0.0.1/api/decision/health   # 后端反代通"
echo "  curl -sI http://127.0.0.1/                       # H5 首页通"
echo "回滚命令(≤60s):"
echo "  bash deploy-zxjiu.sh --rollback"
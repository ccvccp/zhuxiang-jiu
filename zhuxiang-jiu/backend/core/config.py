"""应用配置:CORS / API_BASE / 运行模式 / 角色等级 / 日志"""

import logging
import os
from datetime import datetime, UTC

# CORS 白名单(生产域名 zyjiu.com 同源反代 + 本地调试 localhost/file:// null origin;
# 追加环境可通过环境变量 CORS_ORIGINS 覆盖, 始终为具体域名白名单, 禁止 "*")
CORS_ORIGINS = os.environ.get(
    "CORS_ORIGINS",
    "https://zyjiu.com,https://www.zyjiu.com,"
    "http://localhost:8080,http://localhost:3000,"
    "http://127.0.0.1:8080,http://127.0.0.1:3000,null",
).split(",")

API_BASE = "/api/decision"
START_TIME = datetime.now(UTC)
APP_MODE = {"mode": "mock", "api_base": API_BASE}

# 角色等级(数字越大权限越高)
ROLE_LEVELS = {
    "guest": 0, "member": 1, "agent": 2,
    "store_owner": 3, "admin": 4,
}

ALLOW_METHODS = ["GET", "POST", "PUT", "DELETE", "PATCH", "OPTIONS"]
# X-Api-Key/X-App-Code: 44号 Key 网关双头(45号开放面/浏览器直连
# 跨域调试需要); Nonce/Idempotency-Key: 45号开放面防重放头
ALLOW_HEADERS = ["Authorization", "Content-Type", "X-Role", "X-Member-Id",
                 "X-Agent-Id", "X-Admin-Id",
                 "X-Api-Key", "X-App-Code",
                 "X-Nonce", "X-Idempotency-Key"]


# ============================================================
#  运维坐标(设计文档 §5.6 / 附录 C.8: 硬编码消除, 单一事实源)
# ============================================================
# 消费方: adh_run.py / adh_put.py / adh_upload.py / dh_batch.py / sv73_daily.py
# 三条纪律:
#   1) 一律 env 注入, 代码内**不得出现任何默认明文坐标**(§5.5 约束2)。
#      运维脚本不读 .env, 由 shell 环境变量提供(见 .env.example 第七节)。
#   2) host 为空 = 未配静态坐标 → 调用方直接走 snapshot 实时坐标(铁律1:
#      Pro 每次开机坐标都变, 静态值只是"单发调试快路径", 绝不缓存)。
#   3) 生产 SSH 目标/容器缺失时 fail-hard 并给明确指令, 不静默走旧字面量。

# --- AutoDL 算力机 SSH 静态坐标(仅单发调试快路径; 产线经 AutoDLPool snapshot) ---
ADH_SSH_HOST = os.environ.get("ADH_HOST", "").strip()
ADH_SSH_PORT = int(os.environ.get("ADH_PORT") or 0)
ADH_SSH_USER = os.environ.get("ADH_USER", "").strip() or "root"
ADH_SSH_PASSWORD = os.environ.get("ADH_PASSWORD", "").strip()

# --- 生产机 SSH 目标 + 容器名(dh_batch prod_token / prod_llm_key 用) ---
ZX_PROD_SSH_HOST = os.environ.get("ZX_PROD_SSH_HOST", "").strip()
ZX_PROD_CONTAINER = os.environ.get("ZX_PROD_CONTAINER", "").strip()

# --- sv73 生产 API 基址 ---
# 修真 bug: 旧 dh_batch 第 68 行是纯字面量赋值, 而 docstring 第 45 行承诺
# "配置 env: SV73_API"——env 设了也不生效(声明与实现不一致)。
SV73_API = os.environ.get("SV73_API", "").strip() or "https://zyjiu.com"


def adh_ssh_ready() -> bool:
    """静态坐标是否齐备(齐备才值得试连, 否则直接转 snapshot 开机链)"""
    return bool(ADH_SSH_HOST and ADH_SSH_PORT and ADH_SSH_PASSWORD)


# ============================================================
#  日志配置
# ============================================================
# 通过 LOG_LEVEL 环境变量控制级别(默认 INFO, 排查并发问题可设 DEBUG)
# 测试时由 pytest.ini 的 log_cli 接管输出, basicConfig 幂等不冲突
logging.basicConfig(
    level=os.environ.get("LOG_LEVEL", "INFO").upper(),
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)

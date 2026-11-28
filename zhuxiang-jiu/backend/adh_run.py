"""AutoDL 实例 SSH 执行器(数字人 GPU 轨部署配套)
用法: python adh_run.py "<远端命令>"
连接信息: core.config 的 ADH_* env(2026-10-25 §5.6 起无明文默认坐标);
未配静态坐标或连不上 → adh_power.ssh_connect_auto 走候选序开机 +
snapshot 实时坐标(铁律1: Pro 每次开机 host/port/password 都变)。
调试轨纪律: 只自动开机, 不自动关机(关机生命周期归 dh_batch/产线轨)。
"""
import sys

import paramiko

from core.config import (ADH_SSH_HOST, ADH_SSH_PASSWORD, ADH_SSH_PORT,
                         ADH_SSH_USER, adh_ssh_ready)


def _connect(client) -> None:
    """静态坐标齐备先试连(单发调试快路径); 失败或未配 → 候选序开机。"""
    if adh_ssh_ready():
        try:
            client.connect(ADH_SSH_HOST, port=ADH_SSH_PORT,
                           username=ADH_SSH_USER, password=ADH_SSH_PASSWORD,
                           timeout=30, look_for_keys=False, allow_agent=False)
            return
        except Exception:  # noqa: BLE001
            pass   # 坐标可能已随开机变化(铁律1) → 转 snapshot 实时坐标
    from adh_power import ssh_connect_auto
    if not ssh_connect_auto(client):
        raise RuntimeError(
            "SSH 接通失败: 静态坐标未配/已失效, 且候选序开机回退也未成功。"
            "请检查 ADH_HOST/ADH_PORT/ADH_PASSWORD, 或 ADH_*_PRO_UUIDS + "
            "ADH_API_TOKEN(见 .env.example 第七节)")


def run(cmd: str, timeout: int = 300) -> int:
    client = paramiko.SSHClient()
    client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
    _connect(client)
    try:
        stdin, stdout, stderr = client.exec_command(cmd, timeout=timeout)
        out = stdout.read().decode("utf-8", "replace")
        err = stderr.read().decode("utf-8", "replace")
        code = stdout.channel.recv_exit_status()
        if out:
            print(out)
        if err.strip():
            print("[stderr]", err[-2000:], file=sys.stderr)
        return code
    finally:
        client.close()


if __name__ == "__main__":
    arg = sys.argv[1] if len(sys.argv) > 1 else "whoami && hostname"
    if arg == "-f":
        # 从文件读命令(规避 PowerShell 引号转义地狱)
        with open(sys.argv[2], encoding="utf-8") as f:
            arg = f.read()
    sys.exit(run(arg))

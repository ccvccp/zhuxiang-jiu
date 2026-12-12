"""39号·AI智能网站入口管理模块业务逻辑层(P0)

核心业务(设计文档 §2):
    - 统一入口网关: AI 预判推荐登录方式 + 六通道一页(§2.1)
    - 扫码登录: QR 令牌轮询协议(创建/扫码/确认/ticket 换令牌)(§2.2)
    - AI 风控决策引擎: auth_risk 评分器接入登录决策链(§2.4)
    - 设备指纹 + 可信设备管理(30 天免登录)(§2.3/§2.4)
    - 驻留埋点: 登录事件流水 + 注册归并挂接(§2.6)

复用(设计文档 §1.4):
    - 30号 auth_service: 密码/短信校验 + _login_by_member_id 签发
    - auth_risk 评分器(已建成): 8 因子 4 级动作(allow/step_up/
      challenge/block), 接入决策链闭环
    - attract.attach_registration: 注册归并三合一

降级铁律(设计文档 §2.4): 评分器异常 → 默认 step_up(不裸放)

锁保护:
    扫码确认/换令牌: entry:qr:{qrId}
    生物凭证(P1): entry:bio:{memberId}
"""

import asyncio
import hashlib
import logging
import secrets
from datetime import datetime, UTC

from core.locks import get_lock
from repositories.entry_repository import (
    EntryRepository,
    QR_PENDING, QR_SCANNED, QR_CONFIRMED, QR_EXPIRED, QR_CANCELLED,
    QR_TTL_SECONDS, LOGIN_TICKET_TTL,
    TRUST_DAYS_DEFAULT,
    GUARD_ALLOW, GUARD_STEP_UP, GUARD_CHALLENGE, GUARD_BLOCK,
    MODE_PASSWORD, MODE_SMS, MODE_QR, MODE_FINGERPRINT, MODE_FACE,
    MODE_OAUTH,
)

logger = logging.getLogger(__name__)

# 内置 IP 信誉简表(可扩展; 黑名单段直接触发硬拦截)
IP_REPUTATION_TABLE = {
    "127.0.0.1": "clean", "localhost": "clean",
    "10.": "clean", "192.168.": "clean", "172.16.": "clean",
}
IP_RISK_TYPES = ("clean", "proxy", "vpn", "tor", "blacklist")


def _os_env(key: str, default: str = "") -> str:
    """环境变量读取(WebAuthn 轨开关等)"""
    import os
    return (os.environ.get(key, default) or default).strip()


def _now_iso() -> str:
    return datetime.now(UTC).isoformat()


def _now_ts() -> float:
    import time
    return time.time()


def hash_device_id(fingerprint: str) -> str:
    """弱特征指纹 → 设备 ID(UA/屏幕/语言/时区摘要, 不含持久标识)"""
    return "DV" + hashlib.sha256(
        (fingerprint or "").encode("utf-8")).hexdigest()[:16]


class EntryService:
    """39号·AI智能网站入口管理模块业务逻辑层"""

    def __init__(self):
        self.repo = EntryRepository()

    # ============================================================
    # 设备指纹与识别(AI 预判入口, 设计文档 §2.1)
    # ============================================================

    async def recognize(self, fingerprint: str,
                        ip: str = "") -> dict:
        """入口 AI 预判: 设备识别 → 推荐登录方式排序 + 问候

        口径(设计文档 §1.3): 可信设备(未过期)→生物/免登录优先;
        历史短信用户→短信优先; 全新设备→默认排序。
        """
        device_id = hash_device_id(fingerprint)
        profile = await self.repo.get_fingerprint(device_id)
        known = profile is not None
        # 该设备的历史成功通道(事件流水反查)
        history_modes = []
        if known:
            events = await self.repo.list_events(limit=200)
            seen = set()
            for e in sorted(events, key=lambda x: x.get("eventId", 0),
                            reverse=True):
                mode = e.get("mode")
                if mode and mode not in seen and e.get("success"):
                    seen.add(mode)
                    history_modes.append(mode)
        # 推荐排序: 历史(最近使用优先) → 其余通道补齐
        all_modes = [MODE_QR, MODE_SMS, MODE_PASSWORD,
                     MODE_FINGERPRINT, MODE_FACE, MODE_OAUTH]
        ranked = history_modes + [m for m in all_modes
                                  if m not in history_modes]
        greeting = ""
        if known:
            last = str(profile.get("lastSeenAt") or "")[:10]
            greeting = f"欢迎回来(上次访问 {last})"
        return {
            "deviceId": device_id,
            "knownDevice": known,
            "recommendedModes": ranked[:4],
            "greeting": greeting,
            "fingerprintHint": "弱特征摘要(UA/屏幕/语言/时区), 可随时删除",
        }

    async def register_fingerprint(self, device_id: str) -> dict:
        """记录/刷新设备指纹简档(幂等)"""
        profile = await self.repo.get_fingerprint(device_id)
        now = _now_iso()
        if profile is None:
            record = {"deviceId": device_id,
                      "firstSeenAt": now, "lastSeenAt": now,
                      "seenCount": 1}
        else:
            record = dict(profile)
            record["lastSeenAt"] = now
            record["seenCount"] = int(record.get("seenCount", 1)) + 1
        return await self.repo.save_fingerprint(device_id, record)

    # ============================================================
    # AI 风控决策引擎(设计文档 §2.4)
    # ============================================================

    async def guard(self, member_id: int, mode: str,
                    fingerprint: str = "", ip: str = "",
                    password_status: str = None) -> dict:
        """登录决策: 采集上下文 → auth_risk 评分 → 动作

        降级铁律: 评分器异常 → 默认 step_up(不裸放)。
        决策落库留痕(entry:decisions)。
        """
        device_id = hash_device_id(fingerprint) if fingerprint else ""
        # 设备匹配因子: 可信清单命中 → 常用设备(False=非新设备)
        new_device = None
        if device_id:
            device = await self.repo.get_device(member_id, device_id)
            new_device = device is None
        # 失败计数(IP 维窗口)
        failed = self.repo.get_failed_attempts(f"ip:{ip or 'unknown'}")
        # IP 信誉(内置简表, 未命中 clean)
        ip_risk = "clean"
        for prefix, risk in IP_REPUTATION_TABLE.items():
            if (ip or "").startswith(prefix):
                ip_risk = risk
                break
        # 账龄
        account_age_days = 365.0
        try:
            from repositories.member_repository import MemberRepository
            member = await MemberRepository().get_by_id(member_id)
            if member and member.get("created_at"):
                created = str(member["created_at"])[:10]
                account_age_days = max(
                    0.0, (datetime.now(UTC)
                          - datetime.fromisoformat(created
                                                   + "T00:00:00+00:00")
                          ).days)
        except Exception:
            account_age_days = 365.0
        ctx = {
            "memberId": member_id,
            "failedAttempts": failed,
            "newDevice": new_device,
            "ipRiskType": ip_risk,
            "loginHour": datetime.now(UTC).hour,
            "accountAgeDays": account_age_days,
            "passwordStatus": password_status,
        }
        # 评分(异常降级 step_up 铁律)
        ai_result = None
        degraded = False
        try:
            from services.ai_scoring_auth_service import AuthRiskScorer
            ai_result = await AuthRiskScorer().score(ctx)
        except Exception as exc:
            logger.warning("entry_guard_score_failed: %s", exc)
            degraded = True
        if ai_result is None or not ai_result.get("success"):
            ai_result = {"score": 40.0, "action": GUARD_STEP_UP,
                         "factors": [], "hardBlocked": False}
            degraded = True
        action = ai_result["action"]
        # 可信设备豁免: 未过期 trustedUntil 的设备 risk<70 时放行为 allow
        if device_id and action in (GUARD_ALLOW, GUARD_STEP_UP):
            device = await self.repo.get_device(member_id, device_id)
            if device and str(device.get("trustedUntil", "")) \
                    > _now_iso():
                action = GUARD_ALLOW
        decision_id = await self.repo.next_id("decision")
        record = {
            "decisionId": decision_id,
            "memberId": member_id,
            "mode": mode,
            "deviceId": device_id,
            "ip": ip or "",
            "riskScore": ai_result.get("score", 0),
            "action": action,
            "degraded": degraded,
            "factors": ai_result.get("factors") or [],
            "hardBlocked": bool(ai_result.get("hardBlocked")),
            "reviewStatus": "none",   # P1 反馈回流口径
            "createdAt": _now_iso(),
        }
        await self.repo.save_decision(record)
        return record

    # ============================================================
    # 统一登录端点(设计文档 §2.1: 密码/短信 + 风险自适应)
    # ============================================================

    async def login(self, mode: str, fingerprint: str = "",
                    ip: str = "", phone: str = "",
                    password: str = "", sms_code: str = "") -> dict:
        """统一登录: 校验 → 风控决策 → allow 直发/step_up 待二次

        Raises:
            ValueError: 参数非法/凭证错误/风控拦截
            KeyError: 会员不存在
        """
        if mode not in (MODE_PASSWORD, MODE_SMS):
            raise ValueError(f"统一登录端点暂不支持该通道({mode}, "
                             f"扫码/生物走专用协议端点)")
        if not phone:
            raise ValueError("手机号不能为空")
        from services.auth_service import AuthService
        auth = AuthService()
        if mode == MODE_PASSWORD:
            result = await auth.login(phone=phone, password=password)
            member_id = int(result.get("memberId") or 0)
        else:
            result = await auth.login_by_sms(phone=phone,
                                             code=sms_code)
            member_id = int(result.get("memberId") or 0)
        if not member_id:
            raise ValueError("登录结果缺少会员ID")
        # 风控决策(密码强度因子: 简化口径 strong)
        decision = await self.guard(
            member_id, mode, fingerprint=fingerprint, ip=ip,
            password_status="strong" if mode == MODE_PASSWORD else None)
        self.repo.clear_failed_attempts(f"ip:{ip or 'unknown'}")
        if decision["action"] == GUARD_BLOCK:
            self.repo.bump_failed_attempts(f"ip:{ip or 'unknown'}")
            reasons = decision.get("hardBlocked")
            raise ValueError(
                f"登录被风控拦截(风险分{decision['riskScore']}"
                f"{', 硬约束命中' if reasons else ''}), "
                f"如有疑问请联系客服申诉")
        # 设备记录(登录即记, 无论决策档位)
        device_id = hash_device_id(fingerprint) if fingerprint else ""
        if device_id:
            await self._record_device(member_id, device_id, ip)
            await self.register_fingerprint(device_id)
        # 事件流水
        await self._record_event(member_id, mode, True,
                                 decision["riskScore"], device_id)
        if decision["action"] == GUARD_ALLOW:
            return {"status": "authenticated", "tokens": result,
                    "memberId": member_id, "decision": decision}
        # challenge 分级实化(§1.3 动作映射第三级, 2026-09-29):
        # 有刷脸凭证必须刷脸核身(不给短信捷径——50-70 风险挡
        # 伪造, bio/challenge+verify 核验通过即签发); 无刷脸凭证
        # 降级短信兜底(降级有兜底铁律, 与 step_up 同轨)
        if decision["action"] == GUARD_CHALLENGE:
            face_ready = any(
                c.get("bioType") == MODE_FACE
                and c.get("status") == "active"
                for c in await self.bio_list(member_id))
            if face_ready:
                return {"status": "challenge_required",
                        "challengeMode": "face",
                        "memberId": member_id,
                        "decision": decision,
                        "challengeHint": ("风险等级较高, 需刷脸"
                                          "核身后签发")}
        # step_up / challenge(无刷脸凭证降级): 返回待二次(不签发令牌)
        return {"status": "step_up_required",
                "memberId": member_id, "decision": decision,
                "stepUpHint": ("短信验证码二次核验" if
                               decision["action"] == GUARD_STEP_UP
                               else "短信验证码二次核验(未绑定"
                                    "刷脸凭证, 强核验降级兜底)")}

    async def step_up_verify(self, member_id: int, phone: str,
                             sms_code: str, fingerprint: str = "",
                             ip: str = "") -> dict:
        """step_up 二次验证完成 → 签发令牌

        Raises:
            ValueError: 验证码错误
        """
        from services.auth_service import AuthService
        auth = AuthService()
        result = await auth.login_by_sms(phone=phone, code=sms_code)
        if int(result.get("memberId") or 0) != member_id:
            raise ValueError("二次验证手机号与登录账号不一致")
        device_id = hash_device_id(fingerprint) if fingerprint else ""
        if device_id:
            await self._record_device(member_id, device_id, ip)
        await self._record_event(member_id, MODE_SMS, True, 0,
                                 device_id, note="step_up")
        return {"status": "authenticated", "tokens": result,
                "memberId": member_id}

    # ============================================================
    # 扫码登录协议(设计文档 §2.2)
    # ============================================================

    async def qr_create(self, fingerprint: str = "") -> dict:
        """PC 创建扫码会话(180s 有效)"""
        qr_id = f"QR{secrets.token_hex(8)}"
        seq = await self.repo.next_id("qr")
        record = {
            "qrId": qr_id,
            "seq": seq,
            "status": QR_PENDING,
            "creatorDevice": hash_device_id(fingerprint)
            if fingerprint else "",
            "confirmMemberId": None,
            "loginTicketHash": "",
            "expiresAt": _now_ts() + QR_TTL_SECONDS,
            "createdAt": _now_iso(),
        }
        await self.repo.save_qr(record)
        return {
            "qrId": qr_id,
            # 前端 canvas 可渲染的载荷(对齐 attract 文本载荷惯例)
            "qrPayload": f"ZXBJ-ENTRY:{qr_id}",
            "expiresIn": QR_TTL_SECONDS,
            "statusUrl": f"/api/entry/qr/{qr_id}/status",
        }

    async def qr_confirm(self, qr_id: str, member_id: int,
                         fingerprint: str = "",
                         ip: str = "") -> dict:
        """手机端(已登录态)扫码确认 → 生成一次性 loginTicket

        Raises:
            KeyError: 会话不存在
            ValueError: 状态非法(非 scanned 可确认态)
        """
        async with get_lock(f"entry:qr:{qr_id}"):
            record = await self.repo.get_qr(qr_id)
            if record is None:
                raise KeyError(f"扫码会话不存在(qrId={qr_id})")
            self._qr_expire_if_due(record, qr_id)
            if record["status"] != QR_SCANNED:
                raise ValueError(
                    f"扫码会话状态不可确认(当前{record['status']})")
            # 手机端同样过风控(高风险手机端也须二次, 设计文档 §2.2)
            decision = await self.guard(
                member_id, MODE_QR, fingerprint=fingerprint, ip=ip)
            if decision["action"] == GUARD_BLOCK:
                raise ValueError(
                    f"确认被风控拦截(风险分{decision['riskScore']})")
            ticket = f"LT{secrets.token_hex(12)}"
            ticket_hash = hashlib.sha256(
                ticket.encode()).hexdigest()[:32]
            await self.repo.update_qr(qr_id, {
                "status": QR_CONFIRMED,
                "confirmMemberId": member_id,
                "loginTicketHash": ticket_hash,
                "confirmedAt": _now_iso(),
                "decisionId": decision["decisionId"],
            })
            await self._record_event(member_id, MODE_QR, True,
                                     decision["riskScore"], "",
                                     note="qr_confirm")
            return {"qrId": qr_id, "status": QR_CONFIRMED,
                    "loginTicket": ticket,
                    "ticketTtl": LOGIN_TICKET_TTL,
                    "confirmSide": "mobile"}

    async def qr_scan(self, qr_id: str,
                      mock_member_id: int = None) -> dict:
        """扫码动作(pending → scanned)

        Mock 轨: mock_member_id 提供时直接带入(单端演示/测试);
        真实轨由手机端 confirm 前置触发(或 P2 WebSocket 推送)。
        """
        record = await self.repo.get_qr(qr_id)
        if record is None:
            raise KeyError(f"扫码会话不存在(qrId={qr_id})")
        self._qr_expire_if_due(record, qr_id)
        if record["status"] != QR_PENDING:
            raise ValueError(
                f"扫码会话状态不可扫(当前{record['status']})")
        fields = {"status": QR_SCANNED, "scannedAt": _now_iso()}
        if mock_member_id is not None:
            fields["confirmMemberId"] = mock_member_id
        await self.repo.update_qr(qr_id, fields)
        return {"qrId": qr_id, "status": QR_SCANNED}

    async def qr_status(self, qr_id: str) -> dict:
        """PC 轮询状态(过期惰性标记; confirmed 携带 ticket 兑换指引)"""
        record = await self.repo.get_qr(qr_id)
        if record is None:
            raise KeyError(f"扫码会话不存在(qrId={qr_id})")
        self._qr_expire_if_due(record, qr_id)
        return {"qrId": qr_id, "status": record.get("status"),
                "seq": record.get("seq"),
                "expiresAt": record.get("expiresAt")}

    async def qr_exchange(self, qr_id: str,
                          login_ticket: str) -> dict:
        """PC 用一次性 loginTicket 换 JWT 双令牌(60s TTL, 幂等拒绝)

        Raises:
            KeyError: 会话不存在
            ValueError: 票据无效/已使用/过期
        """
        async with get_lock(f"entry:qr:{qr_id}"):
            record = await self.repo.get_qr(qr_id)
            if record is None:
                raise KeyError(f"扫码会话不存在(qrId={qr_id})")
            self._qr_expire_if_due(record, qr_id)
            if record.get("status") != QR_CONFIRMED:
                raise ValueError(
                    f"会话未确认或已失效(当前{record.get('status')})")
            ticket_hash = hashlib.sha256(
                (login_ticket or "").encode()).hexdigest()[:32]
            if ticket_hash != record.get("loginTicketHash"):
                raise ValueError("登录票据无效")
            member_id = int(record.get("confirmMemberId") or 0)
            if not member_id:
                raise ValueError("会话缺少确认人, 无法签发")
            # 一次性: 立即失效票据防重放
            await self.repo.update_qr(qr_id, {
                "loginTicketHash": "", "status": QR_EXPIRED,
                "exchangedAt": _now_iso()})
            from services.auth_service import AuthService
            tokens = await AuthService()._login_by_member_id(member_id)
            await self._record_event(member_id, MODE_QR, True, 0,
                                     record.get("creatorDevice", ""),
                                     note="qr_exchange")
            return {"status": "authenticated", "tokens": tokens,
                    "memberId": member_id}

    async def qr_cancel(self, qr_id: str) -> dict:
        """取消扫码会话(任一侧; 幂等)"""
        record = await self.repo.get_qr(qr_id)
        if record is None:
            raise KeyError(f"扫码会话不存在(qrId={qr_id})")
        if record.get("status") in (QR_CONFIRMED, QR_EXPIRED,
                                    QR_CANCELLED):
            return {"qrId": qr_id, "status": record["status"]}
        await self.repo.update_qr(qr_id, {
            "status": QR_CANCELLED, "cancelledAt": _now_iso()})
        return {"qrId": qr_id, "status": QR_CANCELLED}

    def _qr_expire_if_due(self, record: dict, qr_id: str) -> None:
        """过期惰性标记(终局态不覆盖)"""
        if record.get("status") in (QR_EXPIRED, QR_CANCELLED,
                                    QR_CONFIRMED):
            return
        if float(record.get("expiresAt") or 0) < _now_ts():
            record["status"] = QR_EXPIRED
            # best-effort 持久化(轮询读路径不因写失败报错)
            try:
                import asyncio
                asyncio.get_event_loop().create_task(
                    self.repo.update_qr(qr_id,
                                        {"status": QR_EXPIRED}))
            except Exception:
                pass

    # ============================================================
    # 可信设备管理(设计文档 §2.3/§2.4)
    # ============================================================

    async def _record_device(self, member_id: int, device_id: str,
                             ip: str = "") -> dict:
        """登录即记设备(不存在则建; 保留 trustedUntil 不覆盖)"""
        device = await self.repo.get_device(member_id, device_id)
        now = _now_iso()
        if device is None:
            record = {"deviceId": device_id, "memberId": member_id,
                      "deviceName": f"设备{device_id[-4:]}",
                      "lastLoginAt": now, "lastIp": ip or "",
                      "riskAvg": 0.0, "trustedUntil": "",
                      "firstLoginAt": now}
        else:
            record = dict(device)
            record.update({"lastLoginAt": now, "lastIp": ip or ""})
        return await self.repo.save_device(member_id, record)

    async def list_devices(self, member_id: int) -> list[dict]:
        devices = await self.repo.list_devices(member_id)
        now = _now_iso()
        for d in devices:
            d["trusted"] = bool(d.get("trustedUntil")
                                and str(d["trustedUntil"]) > now)
        return devices

    async def trust_device(self, member_id: int, device_id: str,
                           days: int = TRUST_DAYS_DEFAULT) -> dict:
        """开启可信免登录(默认 30 天)

        Raises:
            KeyError: 设备未记录(须先登录一次)
        """
        from datetime import timedelta
        device = await self.repo.get_device(member_id, device_id)
        if device is None:
            raise KeyError(
                f"设备未记录(deviceId={device_id}, 须先登录一次)")
        until = (datetime.now(UTC)
                 + timedelta(days=days)).isoformat()
        await self.repo.save_device(member_id, {
            **device, "trustedUntil": until})
        return {**device, "trustedUntil": until, "trusted": True}

    async def remove_device(self, member_id: int,
                            device_id: str) -> dict:
        """删除设备(吊销信任; 幂等)"""
        device = await self.repo.get_device(member_id, device_id)
        if device is not None:
            await self.repo.delete_device(member_id, device_id)
        return {"deviceId": device_id, "removed": True}

    # ============================================================
    # 生物凭证中心(P1, 设计文档 §2.3: WebAuthn 式两段协议)
    # ============================================================

    async def bio_enroll(self, member_id: int, bio_type: str,
                         device_id: str) -> dict:
        """发起绑定: 生成设备挑战(60s)——设备端本地生成凭证对

        合规红线: 原始生物数据永不上送(设计文档 §6), 服务端只存
        publicKeyHash 摘要与绑定关系。

        Raises:
            ValueError: bioType 非法/凭证数超限
        """
        if bio_type not in (MODE_FINGERPRINT, MODE_FACE):
            raise ValueError(f"生物类型非法({bio_type}, 须为"
                             f"{MODE_FINGERPRINT}/{MODE_FACE})")
        existing = await self.repo.list_bio(member_id=member_id,
                                            limit=100)
        active = [b for b in existing
                  if b.get("status") == "active"]
        if len(active) >= 5:
            raise ValueError("生物凭证数已达上限(5), 请先删除旧凭证")
        challenge = f"BC{secrets.token_hex(12)}"
        return {"memberId": member_id, "bioType": bio_type,
                "deviceId": device_id,
                "enrollChallenge": challenge,
                "challengeTtl": 60,
                "hint": "设备端本地生成凭证对(公钥式摘要), "
                        "原始生物数据不上送"}

    async def bio_bind(self, member_id: int, bio_type: str,
                       device_id: str, enroll_challenge: str,
                       public_key_hash: str,
                       credential_name: str = "") -> dict:
        """完成绑定: 登记 publicKeyHash 摘要(不落原始数据)

        Raises:
            ValueError: 参数非法/凭证已存在
        """
        if not public_key_hash or len(public_key_hash) < 8:
            raise ValueError("公钥摘要非法(≥8 字符)")
        existing = await self.repo.list_bio(member_id=member_id,
                                            limit=100)
        if any(b.get("publicKeyHash") == public_key_hash
               for b in existing):
            raise ValueError("该凭证已绑定(勿重复绑定)")
        credential_id = f"BIO{secrets.token_hex(8)}"
        record = {
            "credentialId": credential_id,
            "memberId": member_id,
            "bioType": bio_type,
            "deviceId": device_id,
            "publicKeyHash": public_key_hash,
            "name": credential_name or f"{bio_type}凭证"
                                      f"{credential_id[-4:]}",
            "status": "active",
            "mode": "mock",   # Mock 轨标记(设计文档 §8: strict 可拒)
            "enrolledAt": _now_iso(),
        }
        await self.repo.save_bio(record)
        return record

    async def bio_challenge(self, credential_id: str) -> dict:
        """发起登录挑战(60s 一次性 assertionChallenge)

        Raises:
            KeyError: 凭证不存在
            ValueError: 凭证已吊销
        """
        record = await self.repo.get_bio(credential_id)
        if record is None:
            raise KeyError(f"生物凭证不存在(credentialId={credential_id})")
        if record.get("status") != "active":
            raise ValueError(f"凭证已吊销(当前{record.get('status')})")
        challenge = f"AC{secrets.token_hex(12)}"
        await self.repo.save_bio({
            **record, "lastChallenge": challenge,
            "lastChallengeAt": _now_iso()})
        return {"credentialId": credential_id,
                "assertionChallenge": challenge,
                "challengeTtl": 60,
                "bioType": record.get("bioType")}

    async def _bio_assert_pass(self, credential_id: str,
                              assertion_hash: str) -> dict:
        """生物凭证验签公共段(bio_verify/bio_cloud_verify 共用)

        含: 凭证存在/active 校验 + strict 拒 mock + 挑战时效(60s)
        + 断言匹配(challenge+deviceId 确定性派生, Mock 轨可复现)。

        Raises:
            KeyError: 凭证不存在
            ValueError: 凭证吊销/strict 拒 mock/无挑战/过期/断言失败
        """
        import os as _os
        strict = (_os.environ.get("ENTRY_BIO_MODE", "mock")
                  .strip().lower() == "strict")
        record = await self.repo.get_bio(credential_id)
        if record is None:
            raise KeyError(
                f"生物凭证不存在(credentialId={credential_id})")
        if record.get("status") != "active":
            raise ValueError(f"凭证已吊销(当前{record.get('status')})")
        if strict and record.get("mode") == "mock":
            raise ValueError("strict 模式拒绝 Mock 凭证登录")
        challenge = record.get("lastChallenge") or ""
        if not challenge:
            raise ValueError("无待验证挑战(请先 bio/challenge)")
        challenged_at = str(record.get("lastChallengeAt") or "")
        if challenged_at:
            try:
                delta = (datetime.now(UTC)
                         - datetime.fromisoformat(challenged_at)
                         ).total_seconds()
                if delta > 60:
                    raise ValueError("挑战已过期(60s), 请重新发起")
            except ValueError:
                raise
            except Exception:
                pass
        expected = hashlib.sha256(
            (challenge + str(record.get("deviceId", "")))
            .encode()).hexdigest()[:32]
        if assertion_hash != expected:
            raise ValueError("断言校验失败(设备端验证未通过)")
        return record

    async def bio_verify(self, credential_id: str,
                         assertion_hash: str,
                         ip: str = "") -> dict:
        """验证断言 → 风控决策 → allow 签发令牌

        Mock 轨: assertion 由 challenge+deviceId 确定性派生
        (sha256 前 32 位), 测试可复现。

        Raises:
            KeyError: 凭证不存在
            ValueError: 断言不匹配/挑战过期/风控拦截/strict 拒 mock
        """
        record = await self._bio_assert_pass(credential_id,
                                             assertion_hash)
        member_id = int(record.get("memberId") or 0)
        if not member_id:
            raise ValueError("凭证缺少归属会员")
        return await self._bio_login_finalize(
            record, ip=ip, note="bio_verify")

    async def _bio_login_finalize(self, record: dict,
                                  ip: str = "",
                                  note: str = "bio") -> dict:
        """生物登录公共后链(验签通过后: 风控 → 事件 → 令牌 → 挑战消费)

        bio_verify / webauthn_login_complete 共用(2026-09-29 WebAuthn
        真实轨抽取——前段验签各轨自理, 后链语义统一)。
        """
        member_id = int(record.get("memberId") or 0)
        if not member_id:
            raise ValueError("凭证缺少归属会员")
        # 风控决策(设备为绑定设备 → device_match=0)
        decision = await self.guard(
            member_id, record.get("bioType", MODE_FINGERPRINT),
            fingerprint="", ip=ip)
        if decision["action"] == GUARD_BLOCK:
            raise ValueError(
                f"生物登录被风控拦截(风险分{decision['riskScore']})")
        await self._record_event(member_id, record.get("bioType", ""),
                                 True, decision["riskScore"],
                                 record.get("deviceId", ""),
                                 note=note)
        from services.auth_service import AuthService
        tokens = await AuthService()._login_by_member_id(member_id)
        # 挑战一次性消费
        await self.repo.save_bio({
            **record, "lastChallenge": ""})
        # 生物核验=challenge 级强核验的答案(§1.3 第三级实化,
        # 2026-09-29): 通过生物凭证验证本身即完成核身, challenge
        # 动作同样签发(仅 BLOCK 拦截)
        if decision["action"] in (GUARD_ALLOW, GUARD_CHALLENGE):
            return {"status": "authenticated", "tokens": tokens,
                    "memberId": member_id, "decision": decision}
        return {"status": "step_up_required", "memberId": member_id,
                "decision": decision}

    async def bio_cloud_verify(self, credential_id: str,
                               assertion_hash: str,
                               image_b64: str,
                               ip: str = "") -> dict:
        """刷脸云端辅助核验轨(设计 §2.3 P1 承诺, 2026-09-29 补齐)

        双段协议: 设备本地识别(主轨验签同 bio_verify 确定性派生)
        + 云端 vision() 辅助核验(GLM-4V 判"清晰人脸照+活体迹象")
        ——双过签发。
        降级铁律(对齐 38号审图惯例): LLM 未配置/调用异常 → 回落
        设备轨结果(faceCloudReport.degraded 留痕); 判定"非清晰
        活体人脸" → 拒绝签发(防设备端伪造帧——云端核验的意义)。
        合规红线: 自拍帧 base64 经 data URL 直传 vision, 仅判定
        报告落 faceCloudReport, 人脸图永不落库/落日志。
        """
        record = await self._bio_assert_pass(credential_id,
                                             assertion_hash)
        if record.get("bioType") != MODE_FACE:
            raise ValueError(
                "云端核验轨仅支持刷脸凭证"
                f"(当前{record.get('bioType')})")
        member_id = int(record.get("memberId") or 0)
        if not member_id:
            raise ValueError("凭证缺少归属会员")
        decision = await self.guard(
            member_id, record.get("bioType", ""),
            fingerprint="", ip=ip)
        if decision["action"] == GUARD_BLOCK:
            raise ValueError(
                f"生物登录被风控拦截(风险分{decision['riskScore']})")
        # ---- 云端辅助核验(vision 判照; 失败/未配置降级回落设备轨) ----
        report = {"verdict": "fallback", "degraded": True,
                  "source": "no_image"}
        img = (image_b64 or "").strip()
        if img:
            try:
                from services.llm_client import provider_client
                desc = (await provider_client.vision_async(
                    "核验这张刷脸登录自拍帧, 仅以 JSON 回答: "
                    "{\"face\": <true|false 是否清晰人脸照>, "
                    "\"liveness\": <true|false 是否活体迹象"
                    "(动作/眨眼/张嘴/手持当日字条)>}",
                    f"data:image/jpeg;base64,{img}", "face"))
                if not desc:
                    report = {"verdict": "fallback", "degraded": True,
                              "source": "vision_unavailable"}
                else:
                    compact = desc.replace(" ", "").lower()
                    face_ok = ('"face":true' in compact
                               or "清晰人脸" in desc)
                    live_ok = ('"liveness":true' in compact
                               or "活体" in desc)
                    report = {
                        "verdict": "pass" if (face_ok and live_ok)
                                   else "reject",
                        "degraded": False, "source": "vision",
                        "face": face_ok, "liveness": live_ok}
            except Exception as exc:
                logger.warning(
                    "entry_face_cloud_vision_failsoft: %s", exc)
                report = {"verdict": "fallback", "degraded": True,
                          "source": "vision_error"}
            if report.get("verdict") == "reject":
                raise ValueError("云端核验未通过: 非清晰活体人脸照")
        await self._record_event(member_id, record.get("bioType", ""),
                                 True, decision["riskScore"],
                                 record.get("deviceId", ""),
                                 note="bio_cloud_verify")
        from services.auth_service import AuthService
        tokens = await AuthService()._login_by_member_id(member_id)
        # 挑战一次性消费
        await self.repo.save_bio({
            **record, "lastChallenge": ""})
        # 生物核验=challenge 级强核验的答案(§1.3 第三级实化):
        # 双段核验通过即完成核身, challenge 动作同样签发
        if decision["action"] in (GUARD_ALLOW, GUARD_CHALLENGE):
            return {"status": "authenticated", "tokens": tokens,
                    "memberId": member_id, "decision": decision,
                    "faceCloudReport": report}
        return {"status": "step_up_required", "memberId": member_id,
                "decision": decision, "faceCloudReport": report}

    async def bio_list(self, member_id: int) -> list[dict]:
        return await self.repo.list_bio(member_id=member_id,
                                        limit=100)

    async def bio_revoke(self, member_id: int,
                         credential_id: str) -> dict:
        """吊销凭证(忘记这台设备的生物登录)

        Raises:
            KeyError: 凭证不存在/非本人
        """
        record = await self.repo.get_bio(credential_id)
        if record is None or int(record.get("memberId") or 0) \
                != member_id:
            raise KeyError(
                f"生物凭证不存在(credentialId={credential_id})")
        if record.get("status") == "revoked":
            return record
        updated = {**record, "status": "revoked",
                   "revokedAt": _now_iso()}
        await self.repo.save_bio(updated)
        return updated

    # ============================================================
    # WebAuthn 真实轨(P2 预留落地, 2026-09-30)——设计 §1.2
    # "真实 WebAuthn/ctap": mock 轨零改动叠加, 协议层在
    # entry_webauthn_service(python-fido2), 凭证同落 bio 表
    # ============================================================

    async def webauthn_register_begin(self,
                                      member_id: int) -> dict:
        """发起 WebAuthn 注册(限数铁律同 bio_enroll: active ≤ 5)

        Raises:
            ValueError: 凭证数超限/开关 off
        """
        if _os_env("ENTRY_WEBAUTHN_MODE", "off") != "real":
            raise ValueError(
                "WebAuthn 真实轨未开启(ENTRY_WEBAUTHN_MODE=off)")
        existing = await self.repo.list_bio(member_id=member_id,
                                            limit=100)
        active = [b for b in existing
                  if b.get("status") == "active"]
        if len(active) >= 5:
            raise ValueError("生物凭证数已达上限(5), 请先删除旧凭证")
        from services.entry_webauthn_service import (
            EntryWebauthnService)
        return await EntryWebauthnService().register_begin(
            member_id)

    async def webauthn_register_complete(self, member_id: int,
                                          response: dict,
                                          credential_name: str = ""
                                          ) -> dict:
        """完成注册: fido2 验证 attestation → 凭证落 bio 表

        Raises:
            ValueError: 无挑战/attestation 失败/凭证重复/开关 off
        """
        if _os_env("ENTRY_WEBAUTHN_MODE", "off") != "real":
            raise ValueError(
                "WebAuthn 真实轨未开启(ENTRY_WEBAUTHN_MODE=off)")
        from services.entry_webauthn_service import (
            EntryWebauthnService)
        material = await EntryWebauthnService(
        ).register_complete(member_id, response)
        existing = await self.repo.list_bio(member_id=member_id,
                                            limit=100)
        if any(b.get("publicKeyHash")
               == material["credentialIdHash"]
               for b in existing):
            raise ValueError("该凭证已绑定(勿重复绑定)")
        record = {
            "credentialId": material["credentialId"],
            "memberId": member_id,
            "bioType": MODE_FINGERPRINT,
            "deviceId": "webauthn:platform",
            "publicKeyHash": material["credentialIdHash"],
            "webauthnAttested": material["webauthnAttested"],
            "signCount": material["signCount"],
            "name": credential_name or "WebAuthn 凭证"
                                      f"{material['credentialId'][-4:]}",
            "status": "active",
            "mode": "webauthn",   # 真实轨标记(strict 模式放行)
            "enrolledAt": _now_iso(),
        }
        await self.repo.save_bio(record)
        return record

    async def webauthn_login_begin(self,
                                    credential_id: str) -> dict:
        """发起 WebAuthn 登录挑战

        Raises:
            KeyError: 凭证不存在
            ValueError: 吊销/开关 off/非 webauthn 轨
        """
        if _os_env("ENTRY_WEBAUTHN_MODE", "off") != "real":
            raise ValueError(
                "WebAuthn 真实轨未开启(ENTRY_WEBAUTHN_MODE=off)")
        record = await self.repo.get_bio(credential_id)
        if record is None:
            raise KeyError(
                f"生物凭证不存在(credentialId={credential_id})")
        if record.get("status") != "active":
            raise ValueError(
                f"凭证已吊销(当前{record.get('status')})")
        from services.entry_webauthn_service import (
            EntryWebauthnService)
        return await EntryWebauthnService().login_begin(record)

    async def webauthn_login_complete(self, credential_id: str,
                                      response: dict,
                                      ip: str = "") -> dict:
        """完成登录: fido2 真实验签(origin/rpIdHash/克隆检测)
        → 公共后链(风控/事件/令牌)同 bio_verify

        Raises:
            KeyError: 凭证不存在
            ValueError: 吊销/验签失败/风控拦截/开关 off
        """
        if _os_env("ENTRY_WEBAUTHN_MODE", "off") != "real":
            raise ValueError(
                "WebAuthn 真实轨未开启(ENTRY_WEBAUTHN_MODE=off)")
        record = await self.repo.get_bio(credential_id)
        if record is None:
            raise KeyError(
                f"生物凭证不存在(credentialId={credential_id})")
        if record.get("status") != "active":
            raise ValueError(
                f"凭证已吊销(当前{record.get('status')})")
        from services.entry_webauthn_service import (
            EntryWebauthnService)
        result = await EntryWebauthnService().login_complete(
            record, response)
        # sign_count 递增留痕(克隆检测证据链)
        record["signCount"] = int(record.get("signCount") or 0) + 1
        return await self._bio_login_finalize(
            record, ip=ip, note="webauthn_verify")

    # ============================================================
    # 决策反馈回流(P1, 设计文档 §2.4: 误拦/漏放 → ai_learning)
    # ============================================================

    async def review_decision(self, decision_id: int,
                              verdict: str) -> dict:
        """管理员复核风控决策 → ai_learning 反馈(第 21 档案回流)

        Args:
            verdict: "confirm"(决策正确) / "false_block"(误拦) /
                     "false_allow"(漏放)

        Raises:
            KeyError: 决策不存在
            ValueError: 裁决非法/已复核
        """
        decision = await self.repo.get_decision(decision_id)
        if decision is None:
            raise KeyError(f"决策不存在(decisionId={decision_id})")
        if verdict not in ("confirm", "false_block", "false_allow"):
            raise ValueError(f"裁决非法({verdict}, 须为 confirm/"
                             f"false_block/false_allow)")
        if decision.get("reviewStatus") not in ("none", ""):
            raise ValueError("该决策已复核过(幂等)")
        correct = verdict == "confirm"
        # 反馈语义: 实际期望动作与 AI 决策比对
        factors = []
        for f in decision.get("factors") or []:
            factors.append({
                "name": f.get("name"),
                "score": float(f.get("score") or 0),
                "weight": float(f.get("weight") or 0),
                "contribution": round(
                    float(f.get("contribution") or 0), 4),
            })
        if not factors:
            raise KeyError("决策因子快照缺失, 无法回流")
        from services.ai_learning_service import submit_feedback
        result = await submit_feedback({
            "scorerId": "auth_risk",
            "factors": factors,
            "scoreAtDecision": decision.get("riskScore", 0),
            "actualAction": verdict,
            "correct": correct,
            "note": f"decisionId={decision_id} action="
                    f"{decision.get('action')}",
            "source": "entry",
        })
        await self.repo.update_decision(decision_id, {
            "reviewStatus": verdict,
            "reviewedAt": _now_iso(),
            "reviewCorrect": correct,
        })
        return result

    # ============================================================
    # 角色落地页(P1, 设计文档 §2.5: hub chips 复用 + 登录激励)
    # ============================================================

    async def landing(self, role: str, member_id: int = None) -> dict:
        """登录成功后的角色落地页数据(hub 面板 + 连登激励)"""
        from repositories.hub_repository import ROLE_PANELS
        panels = ROLE_PANELS.get(role, ROLE_PANELS.get("guest", []))
        streak = await self._login_streak(member_id) if member_id \
            else 0
        return {
            "role": role,
            "chips": panels,
            "loginStreak": streak,
            "streakMilestone": self._streak_reward(streak),
            "greeting": self._landing_greeting(streak),
        }

    async def _login_streak(self, member_id: int) -> int:
        """连续登录天数(UTC 日切, 断签归零)"""
        record = await self.repo.get_fingerprint(
            f"streak:{member_id}")
        today = _now_iso()[:10]
        if record is None:
            return 0
        last = str(record.get("lastSeenAt", ""))[:10]
        if last == today:
            return int(record.get("seenCount", 1))
        # 断签: 昨天 → +1; 更早 → 归 1
        from datetime import timedelta
        yesterday = (datetime.now(UTC)
                     - timedelta(days=1)).date().isoformat()
        return int(record.get("seenCount", 1)) + 1 \
            if last == yesterday else 1

    async def touch_login_streak(self, member_id: int) -> int:
        """登录时更新连登计数(幂等当日)"""
        today = _now_iso()[:10]
        key = f"streak:{member_id}"
        record = await self.repo.get_fingerprint(key)
        if record is None:
            count = 1
            record = {"deviceId": key, "firstSeenAt": _now_iso(),
                      "lastSeenAt": _now_iso(), "seenCount": count}
        else:
            last = str(record.get("lastSeenAt", ""))[:10]
            if last == today:
                count = int(record.get("seenCount", 1))
            else:
                from datetime import timedelta
                yesterday = (datetime.now(UTC)
                             - timedelta(days=1)).date().isoformat()
                count = (int(record.get("seenCount", 1)) + 1
                         if last == yesterday else 1)
            record = {**record, "lastSeenAt": _now_iso(),
                      "seenCount": count}
        await self.repo.save_fingerprint(key, record)
        return count

    @staticmethod
    def _streak_reward(streak: int) -> dict:
        """连登里程碑(1/7/30 天递进, 积分账本口径)"""
        milestones = {1: 5, 7: 50, 30: 300}
        for day in sorted(milestones, reverse=True):
            if streak >= day:
                return {"day": day, "points": milestones[day],
                        "hint": f"连续登录{streak}天, "
                                f"达成{day}天里程碑"}
        return {"day": 0, "points": 0, "hint": "明日继续签到升级"}

    @staticmethod
    def _landing_greeting(streak: int) -> str:
        if streak >= 30:
            return f"竹香老友, 已连续陪伴 {streak} 天"
        if streak >= 7:
            return f"欢迎回来, 连续登录 {streak} 天"
        if streak > 1:
            return f"欢迎回来(连续 {streak} 天)"
        return "欢迎来到竹香"

    # ============================================================
    # 事件流水与看板(设计文档 §2.6)
    # ============================================================

    async def _record_event(self, member_id: int, mode: str,
                            success: bool, risk_score: float = 0,
                            device_id: str = "", note: str = "") -> dict:
        event_id = await self.repo.next_id("event")
        record = {"eventId": event_id, "memberId": member_id,
                  "mode": mode, "success": success,
                  "riskScore": risk_score, "deviceId": device_id,
                  "note": note, "createdAt": _now_iso()}
        return await self.repo.save_event(record)

    async def registration_merge(self, member_id: int,
                                 click_id: int = None) -> dict:
        """注册归并挂接(attract 三合一, best-effort 不阻断)"""
        if not click_id:
            return {"merged": False, "reason": "无 click_id"}
        try:
            from services.attract_service import AttractService
            result = await AttractService().attach_registration(
                click_id, member_id)
            return {"merged": True, "result": result}
        except Exception as exc:
            logger.warning("entry_registration_merge_failed: %s", exc)
            return {"merged": False, "reason": str(exc)[:120]}

    async def overview(self) -> dict:
        """入口看板: 通道漏斗/风险分布/决策统计"""
        events = await self.repo.list_events(limit=1000)
        decisions = await self.repo.list_decisions(limit=1000)
        mode_stats = {}
        for e in events:
            m = e.get("mode", "")
            stat = mode_stats.setdefault(
                m, {"attempts": 0, "success": 0})
            stat["attempts"] += 1
            if e.get("success"):
                stat["success"] += 1
        for m, stat in mode_stats.items():
            stat["rate"] = round(
                stat["success"] / stat["attempts"] * 100, 1) \
                if stat["attempts"] else 0.0
        action_stats = {}
        for d in decisions:
            action_stats[d.get("action", "")] = \
                action_stats.get(d.get("action", ""), 0) + 1
        return {
            "modeStats": mode_stats,
            "actionStats": action_stats,
            "totalEvents": len(events),
            "totalDecisions": len(decisions),
            "degradedDecisions": sum(
                1 for d in decisions if d.get("degraded")),
        }

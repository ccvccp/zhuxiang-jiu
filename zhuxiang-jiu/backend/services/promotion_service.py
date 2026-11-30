"""推广码矩阵获利模块业务逻辑层

核心规则(参数可在管理端动态调整):
    一级(直推奖): 每直接推广满 level1Threshold(默认10)人
        → 发放 level1RewardAmount(默认¥20)钱包奖励余额(可叠加, 仅可购物不可提现)
    二级(裂变奖): 直推下线中每有 level2SubPromoterCount(默认6)人
        各自完成推广 level2SubThreshold(默认5)人
        → 发放 level2RewardAmount(默认¥15)钱包奖励余额(仅可购物不可提现)
    积分轨(79号会员流量智能模块, 与钱包轨并行): 每引进 1 注册会员
        → 即时发放 pointsPerReferral(默认300)积分(0=关)

防刷: 一人仅可绑定一次 / 禁自绑 / 祖先链防环 / 撤销码失效 / 无效关系不计业绩
"""

import logging
import secrets

from core.locks import get_lock
from repositories.promotion_repository import (
    PromotionRepository, CODE_PREFIX, CHANNELS,
)
from repositories.member_repository import MemberRepository
from repositories.product_repository import ProductRepository
from services.wallet_service import WalletService
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

REFERRAL_BUSINESS_TZ = ZoneInfo("Asia/Shanghai")

logger = logging.getLogger(__name__)


class PromotionService:
    """推广码矩阵获利模块业务逻辑层"""

    def __init__(self, store: dict = None):
        self.promo_repo = PromotionRepository(store)
        self.member_repo = MemberRepository(store)
        self.product_repo = ProductRepository(store)
        # WalletService 首参是 wallet_repo 而非 store, 需显式构造注入
        from repositories.wallet_repository import WalletRepository
        self.wallet_service = WalletService(
            wallet_repo=WalletRepository(store),
            member_repo=self.member_repo,
        )

    # ============================================================
    # 用户端: 专属推广码
    # ============================================================

    async def claim_promo_code(self, member_id: int, channel: str) -> dict:
        """领取专属推广码(同渠道幂等: 已有生效码直接返回)

        推广码带竹奕品牌标识 ZXBJ 前缀, 可投放于微信小程序/抖音/快手等成熟平台。

        Raises:
            KeyError: 会员不存在
            ValueError: 渠道非法
        """
        if channel not in CHANNELS:
            raise ValueError(f"渠道非法: {channel}, 可选: {', '.join(CHANNELS)}")
        member = await self.member_repo.get_by_id(member_id)
        if not member:
            raise KeyError(f"会员 {member_id} 不存在")

        async with get_lock(f"promotion:code:{member_id}:{channel}"):
            existing = await self.promo_repo.find_active_code(member_id, channel)
            if existing:
                return {
                    "success": True,
                    "code": existing["code"],
                    "channel": channel,
                    "boundCount": existing.get("boundCount", 0),
                    "shareTip": self._share_tip(channel, existing["code"]),
                    "reclaimed": True,
                }
            code = self._generate_code()
            record = {
                "code": code,
                "ownerMemberId": member_id,
                "channel": channel,
                "status": "active",
                "boundCount": 0,
                "createdAt": self._now(),
                "updatedAt": self._now(),
            }
            await self.promo_repo.save_code(record)
            logger.info("promo_code_claimed member=%s channel=%s code=%s",
                        member_id, channel, code)
            return {
                "success": True,
                "code": code,
                "channel": channel,
                "boundCount": 0,
                "shareTip": self._share_tip(channel, code),
                "reclaimed": False,
            }

    async def list_my_codes(self, member_id: int) -> list[dict]:
        """我的推广码列表(附分享文案)"""
        codes = await self.promo_repo.list_codes_by_owner(member_id)
        for c in codes:
            c["shareTip"] = self._share_tip(c.get("channel", "direct"),
                                            c["code"])
        return codes

    @staticmethod
    def _generate_code() -> str:
        """生成推广码: ZXBJ-{6位大写字母数字}"""
        import string
        alphabet = string.ascii_uppercase + string.digits
        suffix = "".join(secrets.choice(alphabet) for _ in range(6))
        return f"{CODE_PREFIX}-{suffix}"

    @staticmethod
    def _share_tip(channel: str, code: str) -> str:
        """各平台分享文案(利用成熟平台流量)"""
        tips = {
            "wechat_miniprogram": f"微信小程序搜索「竹奕酒」, 输入推广码 {code} 注册享新人礼",
            "douyin": f"抖音评论区/私信发送推广码 {code}, 好酒等你来",
            "kuaishou": f"快手粉丝群发布推广码 {code}, 一起喝竹奕",
            "xiaohongshu": f"小红书笔记置顶推广码 {code}, 种草竹奕酒",
            "bilibili": f"B站视频简介挂推广码 {code}, 三连喝好酒",
            "taobao": f"淘宝店铺收藏截图+推广码 {code} 找客服领券",
            "direct": f"直达链接带推广码 {code}, 注册即绑定",
        }
        return tips.get(channel, f"推广码 {code}")

    # ============================================================
    # 用户端: 绑定推广码(新用户)
    # ============================================================

    async def bind_relation(self, code: str, invitee_member_id: int) -> dict:
        """新用户绑定推广码, 建立矩阵关系并触发上级奖励检查

        新人注册原则: 仅"新注册会员"(注册后 24 小时内)的绑定计入推广业绩
        并触发奖励; 老会员绑定成功但不计业绩(关系 status=invalid)、不触发奖励。

        Raises:
            KeyError: 会员不存在
            ValueError: 推广码无效/重复绑定/自绑/成环
        """
        async with get_lock(f"promotion:relation:{invitee_member_id}"):
            invitee = await self.member_repo.get_by_id(invitee_member_id)
            if not invitee:
                raise KeyError(f"会员 {invitee_member_id} 不存在")

            code_record = await self.promo_repo.get_code(code.strip().upper())
            if not code_record:
                raise ValueError(f"推广码不存在: {code}")
            if code_record.get("status") != "active":
                raise ValueError("推广码已失效")
            inviter_id = code_record["ownerMemberId"]
            # 类型归一比较: hash 存储的 ownerMemberId 为字符串, 与 int
            # invitee 直接 == 恒 False 会绕过自绑拦截(E2E 实证)
            if str(inviter_id) == str(invitee_member_id):
                raise ValueError("不能绑定自己的推广码")

            existing = await self.promo_repo.get_relation(invitee_member_id)
            if existing:
                raise ValueError(
                    f"会员 {invitee_member_id} 已绑定过推广码(一人仅可绑定一次)")

            # 祖先链防环: 沿 inviter 向上遍历, 若遇 invitee 则成环
            await self._assert_no_cycle(inviter_id, invitee_member_id)

            # 新人注册原则: 仅新注册会员(24h内)绑定计入业绩并触发奖励
            is_new = self._is_new_member(invitee)

            # v2-E2 设备指纹闸: 弱指纹设备聚集降权(只降权不封号铁律)
            # ——deviceGateEnabled 默认关(灰度), ≥3 关联会员的设备
            # 新绑定不计业绩不发分(绑定本身照常); ≥6 追加管理员告警
            device_dup = False
            if is_new:
                try:
                    settings = await self.promo_repo.get_settings()
                    if settings.get("deviceGateEnabled"):
                        device_id = await self.promo_repo.get_member_device(
                            invitee_member_id)
                        if device_id:
                            n = await self.promo_repo.count_device_members(
                                device_id)
                            if n >= self.DEVICE_DUP_THRESHOLD:
                                device_dup = True
                                logger.info(
                                    "promo_device_gate invitee=%s device=%s "
                                    "cluster=%s(counted→False)",
                                    invitee_member_id, device_id, n)
                            if n >= self.DEVICE_ALERT_THRESHOLD:
                                try:
                                    from services.security_alert_service \
                                        import SecurityAlertService
                                    await SecurityAlertService() \
                                        .notify_growth_alerts(
                                            invitee_member_id, device_id, n)
                                except Exception as alert_err:
                                    logger.warning(
                                        "device_gate_alert_skip: %s",
                                        alert_err)
                except Exception as gate_err:
                    logger.warning("promo_device_gate_skip: %s", gate_err)

            counted = is_new and not device_dup

            relation = {
                "inviteeMemberId": invitee_member_id,
                "inviterMemberId": inviter_id,
                "code": code_record["code"],
                "channel": code_record.get("channel", "direct"),
                "status": "valid" if counted else "invalid",
                "createdAt": self._now(),
            }
            await self.promo_repo.save_relation(relation)
            await self.promo_repo.incr_code_bound(code_record["code"])

            if counted:
                # 79号会员流量智能: 每引进 1 注册会员即时积分奖励
                # (与下方钱包轨并行, fail-soft 不阻断绑定主流程)
                await self._award_referral_points(
                    inviter_id, invitee_member_id)
                # 触发上级奖励检查(直推达标 → 上线裂变达标), 最多上溯 2 级
                triggered = [inviter_id]
                parent = await self.promo_repo.get_relation(inviter_id)
                if parent and parent.get("status") == "valid":
                    triggered.append(parent["inviterMemberId"])
                for member_id in triggered:
                    await self._check_rewards(member_id)

            return {
                "success": True,
                "inviteeMemberId": invitee_member_id,
                "inviterMemberId": inviter_id,
                "code": code_record["code"],
                "counted": counted,
                "countedNote": (
                    "" if counted
                    else ("设备指纹聚集降权(同设备多号, v2-E2 设备闸)"
                          if device_dup
                          else "老会员绑定不计入推广业绩(新人注册原则)")),
            }

    _NEW_MEMBER_WINDOW = timedelta(hours=24)

    # v2-E2 设备指纹闸阈值(弱指纹仅降权不封号铁律)
    DEVICE_DUP_THRESHOLD = 3      # 同设备关联 ≥3 会员 → 新绑定不计业绩
    DEVICE_ALERT_THRESHOLD = 6     # 同设备关联 ≥6 会员 → 追加管理员告警

    @classmethod
    def _is_new_member(cls, invitee: dict) -> bool:
        """新人注册原则: 注册后 24 小时内视为新人(无注册时间的旧数据不计)"""
        created = invitee.get("created_at") or invitee.get("createdAt")
        if not created:
            return False
        try:
            created_dt = datetime.fromisoformat(
                str(created).replace("Z", "+00:00"))
        except ValueError:
            return False
        now = datetime.now(created_dt.tzinfo) if created_dt.tzinfo \
            else datetime.now()
        return (now - created_dt) <= cls._NEW_MEMBER_WINDOW

    async def _assert_no_cycle(self, inviter_id: int, invitee_member_id: int,
                               max_depth: int = 50):
        """沿 inviter 祖先链上溯, invitee 已在链上则拒绝(防 A→B→A 环)"""
        current = inviter_id
        for _ in range(max_depth):
            relation = await self.promo_repo.get_relation(current)
            if not relation:
                return
            current = relation["inviterMemberId"]
            # 类型归一比较(同自绑拦截: hash 存储为字符串)
            if str(current) == str(invitee_member_id):
                raise ValueError("绑定失败: 推广关系成环")

    # ============================================================
    # 79号会员流量智能模块: 引进注册积分轨(与钱包轨并行)
    # ============================================================

    REFERRAL_POINTS_SOURCE = "traffic79"

    @staticmethod
    def _referral_month_key(created_at: str, tz=REFERRAL_BUSINESS_TZ) -> str:
        """把 UTC 存储时间转换到明确的上海业务时区后返回月份键。"""
        try:
            created = datetime.fromisoformat(
                str(created_at).replace("Z", "+00:00"))
        except ValueError:
            return ""
        if created.tzinfo is None:
            created = created.replace(tzinfo=UTC)
        return created.astimezone(tz).strftime("%Y-%m")

    async def _award_referral_points(self, inviter_id: int,
                                     invitee_member_id: int) -> dict | None:
        """每引进 1 注册会员发积分 + 站内信(79号 P1 / v2-E3 延迟轨)

        规则: pointsPerReferral(默认 300, 0=关)——绑定计业绩(counted=True)
        时触发, 与 _check_rewards 钱包轨并行互不影响。
        v2-E3: referralEscrowEnabled=True → 延迟发放(写 escrow 记录,
        观察期 escrowDays 后活跃达标才发); False(默认) → 现行即时。
        幂等(双域): points 流水 refId=traffic79:{invitee} +
        escrow 表同 refId——开关切换不产生双发。
        fail-soft(异常不阻断绑定主流程)。
        """
        try:
            settings = await self.promo_repo.get_settings()
            if not settings.get("enabled", True):
                return None
            points = int(settings.get("pointsPerReferral", 300) or 0)
            if points <= 0:
                return None

            # v2-E4 阶梯: 当月引进数达档 → 档位分值覆盖
            # (referralTierElite=0 关阶梯回基础分; 绑定 createdAt 先转
            #  上海业务时区再取月份, 与当前月份使用同一时间口径)
            tier_elite = int(settings.get("referralTierElite", 50) or 0)
            if tier_elite > 0:
                month_prefix = datetime.now(REFERRAL_BUSINESS_TZ).strftime("%Y-%m")
                team = await self.promo_repo.list_team(inviter_id)
                month_count = len([
                    r for r in team
                    if self._referral_month_key(r.get("createdAt", ""))
                    == month_prefix])
                tier_king = int(settings.get("referralTierKing", 200) or 0)
                if tier_king > 0 and month_count >= tier_king:
                    points = int(
                        settings.get("referralTierKingPts", 500) or points)
                elif month_count >= tier_elite:
                    points = int(
                        settings.get("referralTierElitePts", 400) or points)

            from services.points_service import PointsService
            marker = f"{self.REFERRAL_POINTS_SOURCE}:{invitee_member_id}"
            points_svc = PointsService()
            existing = await points_svc.repo.list_logs(
                inviter_id, source=self.REFERRAL_POINTS_SOURCE, limit=200)
            if any(l.get("refId") == marker for l in existing):
                return None   # 该 invitee 已发放(即时轨幂等)
            escrow_existing = await self.promo_repo.get_escrow_by_refid(
                marker)
            if escrow_existing:
                return None   # 该 invitee 已建 escrow(延迟轨幂等)

            # ---- v2-E3 延迟结算轨: 写 escrow 不发分 ----
            if settings.get("referralEscrowEnabled"):
                days = max(1, int(settings.get("escrowDays", 7) or 7))
                deadline = (datetime.now(UTC)
                            + timedelta(days=days)).isoformat()
                escrow = {
                    "escrowId": await self.promo_repo.next_escrow_id(),
                    "userId": inviter_id,
                    "source": self.REFERRAL_POINTS_SOURCE,
                    "refId": marker,
                    "points": points,
                    "state": "pending",
                    "deadline": deadline,
                    "createdAt": self._now(),
                    "settledAt": "",
                    "reason": "",
                }
                await self.promo_repo.save_escrow(escrow)
                logger.info("promo_referral_escrow inviter=%s invitee=%s "
                            "points=%s deadline=%s",
                            inviter_id, invitee_member_id, points, deadline)
                # 80号缺口2: 被邀新人礼(与引荐分同事务, fail-soft)
                from services.growth80_service import Growth80Service
                await Growth80Service().award_newcomer(invitee_member_id)
                # 观察期站内信(预期管理)
                try:
                    from repositories.message_repository import (
                        CHANNEL_INMAIL, CATEGORY_MEMBER,
                    )
                    from services.message_service import MessageService
                    await MessageService().send_message(
                        user_id=inviter_id,
                        channel=CHANNEL_INMAIL,
                        title="推荐奖励进入观察期",
                        content=(f"您推荐的会员已成功注册，+{points} 积分"
                                 f"将在 {days} 天活跃观察期后到账。"),
                        category=CATEGORY_MEMBER,
                    )
                except Exception as notify_err:
                    logger.warning(
                        "promo_escrow_notify_failed inviter=%s: %s",
                        inviter_id, notify_err)
                return {"escrow": True, "points": points,
                        "deadline": deadline, "escrowId": escrow["escrowId"]}

            # ---- 现行即时轨 ----
            result = await points_svc.earn_points(
                inviter_id, points,
                source=self.REFERRAL_POINTS_SOURCE,
                ref_id=marker,
                ref_desc=(f"引进注册会员奖励(会员 {invitee_member_id},"
                          f" 79号会员流量智能模块)"))
            logger.info("promo_referral_points inviter=%s invitee=%s "
                        "points=%s", inviter_id, invitee_member_id, points)

            # 80号缺口2: 被邀新人礼(与引荐分同事务, fail-soft)
            from services.growth80_service import Growth80Service
            await Growth80Service().award_newcomer(invitee_member_id)

            # 站内信通知(fail-soft——通知失败不影响已发积分)
            try:
                from repositories.message_repository import (
                    CHANNEL_INMAIL, CATEGORY_MEMBER,
                )
                from services.message_service import MessageService
                await MessageService().send_message(
                    user_id=inviter_id,
                    channel=CHANNEL_INMAIL,
                    title="会员推荐奖励到账",
                    content=(f"您推荐的会员已成功注册，+{points} 积分已到账。"
                             f"继续分享您的推广码，"
                             f"每引进一位好友注册即得积分！"),
                    category=CATEGORY_MEMBER,
                )
            except Exception as notify_err:
                logger.warning("promo_referral_notify_failed inviter=%s: %s",
                               inviter_id, notify_err)

            return {"points": points,
                    "logId": result.get("logId"),
                    "balance": result.get("balance")}
        except Exception as exc:
            logger.warning("promo_referral_points_failed inviter=%s "
                           "invitee=%s: %s",
                           inviter_id, invitee_member_id, exc)
            return None

    # ============================================================
    # 核心: 矩阵奖励检查(绑定触发)
    # ============================================================

    async def _check_rewards(self, member_id: int):
        """检查会员的两级奖励达成情况(在 relation 锁内调用,再加会员锁防并发)"""
        async with get_lock(f"promotion:reward:{member_id}"):
            settings = await self.promo_repo.get_settings()
            if not settings.get("enabled", True):
                return

            # ---------- 一级: 直推奖(每满 N 人发一轮钱包奖励) ----------
            l1_threshold = int(settings.get("level1Threshold", 10))
            l1_amount = float(settings.get("level1RewardAmount", 20))
            team = await self.promo_repo.list_team(member_id)
            n1 = len(team)
            c1 = await self.promo_repo.count_rewards(member_id, "wallet")
            if l1_threshold > 0 and l1_amount > 0 and n1 >= l1_threshold * (c1 + 1):
                cycle = c1 + 1
                reward = {
                    "rewardId": await self.promo_repo.next_reward_id(),
                    "memberId": member_id,
                    "rewardType": "wallet",
                    "cycle": cycle,
                    "amount": l1_amount,
                    "status": "issued",
                    "detail": f"直推满{l1_threshold}人第{cycle}轮",
                    "createdAt": self._now(),
                }
                await self.promo_repo.save_reward(reward)
                await self.wallet_service.deposit_reward(
                    member_id, l1_amount,
                    description=f"推广矩阵奖励(直推第{cycle}轮)")
                logger.info("promo_l1_reward member=%s cycle=%s amount=%.2f",
                            member_id, cycle, l1_amount)

            # ---------- 二级: 裂变奖(每 M 个达标下线发一轮钱包现金) ----------
            l2_count = int(settings.get("level2SubPromoterCount", 6))
            l2_threshold = int(settings.get("level2SubThreshold", 5))
            l2_amount = float(settings.get("level2RewardAmount", 15))
            qualified = 0
            for relation in team:
                sub_team = await self.promo_repo.list_team(
                    relation["inviteeMemberId"])
                if len(sub_team) >= l2_threshold:
                    qualified += 1
            c2 = await self.promo_repo.count_rewards(member_id, "wallet_l2")
            if (l2_count > 0 and l2_threshold > 0 and l2_amount > 0
                    and qualified >= l2_count * (c2 + 1)):
                cycle = c2 + 1
                reward = {
                    "rewardId": await self.promo_repo.next_reward_id(),
                    "memberId": member_id,
                    "rewardType": "wallet_l2",
                    "cycle": cycle,
                    "amount": l2_amount,
                    "status": "issued",
                    "detail": (f"{l2_count}个下线各推广满{l2_threshold}人"
                               f"第{cycle}轮"),
                    "createdAt": self._now(),
                }
                await self.promo_repo.save_reward(reward)
                await self.wallet_service.deposit_reward(
                    member_id, l2_amount,
                    description=f"推广矩阵奖励(裂变第{cycle}轮)")
                logger.info("promo_l2_reward member=%s cycle=%s qualified=%s "
                            "amount=%.2f", member_id, cycle, qualified,
                            l2_amount)

    # ============================================================
    # 用户端: 推广统计/团队/奖励
    # ============================================================

    async def get_my_funnel(self, member_id: int) -> dict:
        """我的引流漏斗(79号会员流量智能模块)

        各推广码点击数(attract 短码点击链)/注册数(归因表)/积分奖励
        (traffic79 流水)汇总——会员个人维度的引流转化数据面。
        """
        from repositories.attract_repository import AttractRepository
        from services.points_service import PointsService

        codes = await self.list_my_codes(member_id)
        attract_repo = AttractRepository()

        # 注册数: 按我的码集合匹配归因(不按 promoterId——生产 Redis
        # 存量 ownerMemberId 为字符串, int 过滤恒 False 类型坑, 实证)
        my_codes = {c["code"] for c in codes}
        attrs = await attract_repo.list_attributions(limit=2000)
        reg_by_code: dict[str, int] = {}
        for a in attrs:
            key = str(a.get("code", ""))
            if key in my_codes:
                reg_by_code[key] = reg_by_code.get(key, 0) + 1

        code_rows = []
        total_clicks = total_registered = 0
        for c in codes:
            code = c["code"]
            clicks = await attract_repo.list_clicks(code=code, limit=1000)
            registered = reg_by_code.get(code, 0)
            code_rows.append({
                "code": code,
                "channel": c.get("channel", "direct"),
                "shareTip": c.get("shareTip", ""),
                "clicks": len(clicks),
                "registered": registered,
            })
            total_clicks += len(clicks)
            total_registered += registered

        points_logs = await PointsService().repo.list_logs(
            member_id, source=self.REFERRAL_POINTS_SOURCE, limit=200)
        points_earned = sum(int(l.get("points", 0)) or 0
                            for l in points_logs)

        # v2-E3: 观察中额度(escrow pending 求和, 会员可见预期)
        pending_points = sum(
            int(e.get("points", 0) or 0)
            for e in await self.promo_repo.list_escrows(
                state="pending", user_id=member_id, limit=200))

        return {
            "codes": code_rows,
            "totals": {
                "codes": len(code_rows),
                "clicks": total_clicks,
                "registered": total_registered,
                "pointsEarned": points_earned,
                "pendingPoints": pending_points,
                "conversionRate": (round(total_registered / total_clicks, 4)
                                   if total_clicks else 0.0),
            },
        }

    async def get_my_stats(self, member_id: int) -> dict:
        """我的推广统计: 下线数/达标下线数/奖励/奖励余额"""
        settings = await self.promo_repo.get_settings()
        l2_threshold = int(settings.get("level2SubThreshold", 100))
        l2_count = int(settings.get("level2SubPromoterCount", 50))

        team = await self.promo_repo.list_team(member_id)
        qualified = 0
        for relation in team:
            sub_team = await self.promo_repo.list_team(
                relation["inviteeMemberId"])
            if len(sub_team) >= l2_threshold:
                qualified += 1

        wallet_reward = 0.0
        account = await self.wallet_service.wallet_repo.get_account(member_id)
        if account:
            wallet_reward = float(account.get("rewardBalance", 0))

        wine_available = await self.promo_repo.list_rewards(
            member_id=member_id, reward_type="wine_qualify", status="issued")

        return {
            "memberId": member_id,
            "directCount": len(team),
            "level1Threshold": int(settings.get("level1Threshold", 10)),
            "level1RewardAmount": float(settings.get("level1RewardAmount", 20)),
            "qualifiedSubCount": qualified,
            "level2SubPromoterCount": l2_count,
            "level2SubThreshold": l2_threshold,
            "level2RewardAmount": float(
                settings.get("level2RewardAmount", 15)),
            "wineMinPrice": float(settings.get("wineMinPrice", 200)),
            "rewardBalance": wallet_reward,
            "rewardBalanceNote": "仅可购买本站产品,不可提现",
            "wineQualifyAvailable": len(wine_available),
            "walletRewardCycles": await self.promo_repo.count_rewards(
                member_id, "wallet"),
        }

    async def list_my_team(self, member_id: int) -> list[dict]:
        """我的下线列表(附各自推广数)"""
        team = await self.promo_repo.list_team(member_id)
        result = []
        for relation in team:
            sub_count = len(await self.promo_repo.list_team(
                relation["inviteeMemberId"]))
            invitee = await self.member_repo.get_by_id(
                relation["inviteeMemberId"])
            result.append({
                "inviteeMemberId": relation["inviteeMemberId"],
                "nickname": (invitee or {}).get("nickname", ""),
                "channel": relation.get("channel"),
                "subCount": sub_count,
                "boundAt": relation.get("createdAt"),
            })
        return result

    async def list_my_rewards(self, member_id: int) -> list[dict]:
        """我的奖励记录(钱包轮次+领酒资格)"""
        return await self.promo_repo.list_rewards(member_id=member_id)

    # ============================================================
    # 用户端: 领酒(二级奖励核销)
    # ============================================================

    async def claim_wine(self, member_id: int, product_id: str,
                         address: str) -> dict:
        """领取奖励酒: 核销一个领酒资格, 从活动酒池选 1 瓶(价格≥wineMinPrice)

        Raises:
            KeyError: 会员不存在
            ValueError: 无可用资格/产品不在池/地址为空
        """
        if not address or len(address.strip()) < 5:
            raise ValueError("请填写完整收货地址")
        member = await self.member_repo.get_by_id(member_id)
        if not member:
            raise KeyError(f"会员 {member_id} 不存在")

        async with get_lock(f"promotion:claim:{member_id}"):
            available = await self.promo_repo.list_rewards(
                member_id=member_id, reward_type="wine_qualify",
                status="issued")
            if not available:
                raise ValueError("暂无可领取的奖励酒资格")

            product = await self._get_eligible_product(product_id)
            if not product:
                raise ValueError(
                    f"产品 {product_id} 不在活动酒池或价格未达标")

            reward = available[0]  # 先到先核销(最早一轮)
            await self.promo_repo.update_reward_status(
                reward["rewardId"], "used")
            claim = {
                "claimId": await self.promo_repo.next_claim_id(),
                "memberId": member_id,
                "rewardId": reward["rewardId"],
                "productId": product["product_id"],
                "productName": product.get("name", ""),
                "address": address.strip(),
                "status": "pending_shipped",
                "createdAt": self._now(),
                "shippedAt": "",
            }
            await self.promo_repo.save_wine_claim(claim)
            logger.info("promo_wine_claimed member=%s product=%s reward=%s",
                        member_id, product_id, reward["rewardId"])
            return {"success": True, **claim}

    async def list_eligible_products(self) -> list[dict]:
        """活动酒池: 价格 ≥ wineMinPrice 的竹奕酒"""
        settings = await self.promo_repo.get_settings()
        min_price = float(settings.get("wineMinPrice", 200))
        configured = settings.get("eligibleProductIds")
        products = await self.product_repo.list_products()
        result = []
        for p in products:
            price = float(p.get("price", 0))
            if configured is not None:
                if p["product_id"] in configured and price >= min_price:
                    result.append(self._brief_product(p))
            elif price >= min_price:
                result.append(self._brief_product(p))
        return result

    async def _get_eligible_product(self, product_id: str) -> dict | None:
        """校验产品在活动池且价格达标, 返回产品或 None"""
        settings = await self.promo_repo.get_settings()
        min_price = float(settings.get("wineMinPrice", 200))
        configured = settings.get("eligibleProductIds")
        product = await self.product_repo.get_by_id(product_id)
        if not product:
            return None
        price = float(product.get("price", 0))
        if price < min_price:
            return None
        if configured is not None and product_id not in configured:
            return None
        return product

    @staticmethod
    def _brief_product(p: dict) -> dict:
        return {
            "productId": p["product_id"],
            "name": p.get("name", ""),
            "price": float(p.get("price", 0)),
            "brand": p.get("brand", "竹奕"),
        }

    # ============================================================
    # 用户端: 奖励余额购买本站产品
    # ============================================================

    async def reward_purchase(self, member_id: int, product_id: str,
                              quantity: int = 1) -> dict:
        """奖励余额购买本站产品(不可提现的钱包奖励的唯一出口)

        Raises:
            KeyError: 产品不存在
            ValueError: 数量非法/奖励余额不足
        """
        if quantity < 1:
            raise ValueError("购买数量至少为 1")
        product = await self.product_repo.get_by_id(product_id)
        if not product:
            raise KeyError(f"产品 {product_id} 不存在")
        amount = round(float(product.get("price", 0)) * quantity, 2)

        order_id = f"ZXBJ-RP-{self._now().replace(':', '').replace('-', '').replace('.', '').replace('+', '')[:17]}"
        pay = await self.wallet_service.pay_with_reward(
            member_id, amount, order_id=order_id,
            description=f"奖励余额购买 {product.get('name', product_id)} x{quantity}")
        return {
            "success": True,
            "orderId": order_id,
            "productId": product_id,
            "productName": product.get("name", ""),
            "quantity": quantity,
            "amount": amount,
            "rewardBalanceAfter": pay["rewardBalanceAfter"],
            "txNo": pay["txNo"],
        }

    # ============================================================
    # 管理端: 参数配置
    # ============================================================

    async def get_settings(self) -> dict:
        return await self.promo_repo.get_settings()

    async def update_settings(self, fields: dict, admin: str = "admin") -> dict:
        """管理端修改参数(校验合法性), 新绑定即时按新参数计算奖励

        Raises:
            ValueError: 参数非法
        """
        allowed = ("enabled", "level1Threshold", "level1RewardAmount",
                   "level2SubPromoterCount", "level2SubThreshold",
                   "level2RewardAmount", "wineMinPrice", "eligibleProductIds",
                   "pointsPerReferral", "sharePointsPerAction",
                   "shareDailyLimit", "welcomeNewcomerPoints",
                   "deviceGateEnabled", "referralEscrowEnabled",
                   "escrowDays", "escrowUnlockOrder",
                   "referralTierElite", "referralTierKing",
                   "referralTierElitePts", "referralTierKingPts")
        updates = {k: v for k, v in fields.items() if k in allowed}
        if not updates:
            raise ValueError(f"无可更新字段, 支持: {', '.join(allowed)}")

        if "pointsPerReferral" in updates:
            v = int(updates["pointsPerReferral"])
            if v < 0:
                raise ValueError("引进积分(79号)须 ≥ 0(0=关闭)")
            updates["pointsPerReferral"] = v
        if "sharePointsPerAction" in updates:
            v = int(updates["sharePointsPerAction"])
            if v < 0:
                raise ValueError("分享计分(80号)须 ≥ 0(0=关闭)")
            updates["sharePointsPerAction"] = v
        if "shareDailyLimit" in updates:
            v = int(updates["shareDailyLimit"])
            if v < 0:
                raise ValueError("分享日上限(80号)须 ≥ 0")
            updates["shareDailyLimit"] = v
        if "welcomeNewcomerPoints" in updates:
            v = int(updates["welcomeNewcomerPoints"])
            if v < 0:
                raise ValueError("新人礼积分(80号)须 ≥ 0(0=关闭)")
            updates["welcomeNewcomerPoints"] = v
        if "deviceGateEnabled" in updates:
            updates["deviceGateEnabled"] = bool(updates["deviceGateEnabled"])
        if "referralEscrowEnabled" in updates:
            updates["referralEscrowEnabled"] = bool(
                updates["referralEscrowEnabled"])
        if "escrowDays" in updates:
            v = int(updates["escrowDays"])
            if v < 1:
                raise ValueError("观察期天数(80号E3)须 ≥ 1")
            updates["escrowDays"] = v
        if "escrowUnlockOrder" in updates:
            updates["escrowUnlockOrder"] = bool(
                updates["escrowUnlockOrder"])
        if "referralTierElite" in updates:
            v = int(updates["referralTierElite"])
            if v < 0:
                raise ValueError("精英档阈值(80号E4)须 ≥ 0(0=关阶梯)")
            updates["referralTierElite"] = v
        if "referralTierKing" in updates:
            v = int(updates["referralTierKing"])
            if v < 0:
                raise ValueError("王者档阈值(80号E4)须 ≥ 0")
            updates["referralTierKing"] = v
        if "referralTierElitePts" in updates:
            v = int(updates["referralTierElitePts"])
            if v < 0:
                raise ValueError("精英档积分(80号E4)须 ≥ 0")
            updates["referralTierElitePts"] = v
        if "referralTierKingPts" in updates:
            v = int(updates["referralTierKingPts"])
            if v < 0:
                raise ValueError("王者档积分(80号E4)须 ≥ 0")
            updates["referralTierKingPts"] = v

        if "level1Threshold" in updates:
            v = int(updates["level1Threshold"])
            if v < 1:
                raise ValueError("一级阈值须 ≥ 1")
            updates["level1Threshold"] = v
        if "level1RewardAmount" in updates:
            v = float(updates["level1RewardAmount"])
            if v < 0:
                raise ValueError("一级奖励金额须 ≥ 0")
            updates["level1RewardAmount"] = round(v, 2)
        if "level2SubPromoterCount" in updates:
            v = int(updates["level2SubPromoterCount"])
            if v < 1:
                raise ValueError("二级达标下线数须 ≥ 1")
            updates["level2SubPromoterCount"] = v
        if "level2SubThreshold" in updates:
            v = int(updates["level2SubThreshold"])
            if v < 1:
                raise ValueError("下线推广阈值须 ≥ 1")
            updates["level2SubThreshold"] = v
        if "level2RewardAmount" in updates:
            v = float(updates["level2RewardAmount"])
            if v < 0:
                raise ValueError("二级奖励金额须 ≥ 0")
            updates["level2RewardAmount"] = round(v, 2)
        if "wineMinPrice" in updates:
            v = float(updates["wineMinPrice"])
            if v < 0:
                raise ValueError("奖励酒最低价须 ≥ 0")
            updates["wineMinPrice"] = round(v, 2)
        if "enabled" in updates:
            updates["enabled"] = bool(updates["enabled"])
        if "eligibleProductIds" in updates and updates["eligibleProductIds"] is not None:
            if not isinstance(updates["eligibleProductIds"], list):
                raise ValueError("eligibleProductIds 须为产品ID数组或 null(自动)")
            valid_ids = []
            for pid in updates["eligibleProductIds"]:
                product = await self.product_repo.get_by_id(pid)
                if not product:
                    raise ValueError(f"产品不存在: {pid}")
                if float(product.get("price", 0)) < float(
                        (await self.promo_repo.get_settings()).get(
                            "wineMinPrice", 200)):
                    raise ValueError(
                        f"产品 {pid} 价格低于 wineMinPrice, 不可入池")
                valid_ids.append(pid)
            updates["eligibleProductIds"] = valid_ids

        updates["updatedAt"] = self._now()
        updates["updatedBy"] = admin
        result = await self.promo_repo.update_settings(updates)
        logger.info("promo_settings_updated by=%s fields=%s", admin,
                    list(updates.keys()))
        return result

    # ============================================================
    # 管理端: 关系/奖励/领酒管理
    # ============================================================

    async def admin_list_relations(self, inviter_member_id: int = None,
                                   status: str = None,
                                   limit: int = 200) -> list[dict]:
        return await self.promo_repo.list_relations(
            inviter_member_id=inviter_member_id, status=status, limit=limit)

    async def admin_list_rewards(self, member_id: int = None,
                                 reward_type: str = None,
                                 status: str = None,
                                 limit: int = 200) -> list[dict]:
        return await self.promo_repo.list_rewards(
            member_id=member_id, reward_type=reward_type, status=status,
            limit=limit)

    async def admin_list_wine_claims(self, member_id: int = None,
                                     status: str = None,
                                     limit: int = 200) -> list[dict]:
        return await self.promo_repo.list_wine_claims(
            member_id=member_id, status=status, limit=limit)

    async def admin_ship_wine(self, claim_id: int) -> dict:
        """领酒发货流转: pending_shipped → shipped → done

        Raises:
            KeyError: 记录不存在
            ValueError: 状态不可流转
        """
        claim = await self.promo_repo.get_wine_claim(claim_id)
        if not claim:
            raise KeyError(f"领酒记录 {claim_id} 不存在")
        if claim["status"] == "pending_shipped":
            fields = {"status": "shipped", "shippedAt": self._now()}
        elif claim["status"] == "shipped":
            fields = {"status": "done"}
        else:
            raise ValueError(f"记录已是终态(当前: {claim['status']})")
        return await self.promo_repo.update_wine_claim(claim_id, fields)

    async def admin_revoke_code(self, code: str) -> dict:
        """撤销推广码(撤销后不可再绑定, 已建立关系不受影响)"""
        code = code.strip().upper()
        record = await self.promo_repo.get_code(code)
        if not record:
            raise KeyError(f"推广码 {code} 不存在")
        result = await self.promo_repo.update_code_status(code, "revoked")
        return {"success": True, "code": code, "status": result.get("status")}

    async def admin_invalidate_relation(self, invitee_member_id: int) -> dict:
        """作废绑定关系(不计入上级业绩; 再次调用可恢复)"""
        relation = await self.promo_repo.get_relation(invitee_member_id)
        if not relation:
            raise KeyError(f"会员 {invitee_member_id} 无绑定关系")
        new_status = "invalid" if relation.get("status") == "valid" else "valid"
        result = await self.promo_repo.update_relation_status(
            invitee_member_id, new_status)
        return {"success": True, "inviteeMemberId": invitee_member_id,
                "status": result.get("status")}

    async def admin_grant_reward(self, member_id: int, reward_type: str,
                                 amount: float = 0,
                                 detail: str = "管理端手动补发") -> dict:
        """手动补发奖励(钱包奖励余额或领酒资格)

        Raises:
            KeyError: 会员不存在
            ValueError: 类型/金额非法
        """
        member = await self.member_repo.get_by_id(member_id)
        if not member:
            raise KeyError(f"会员 {member_id} 不存在")
        if reward_type not in ("wallet", "wine_qualify"):
            raise ValueError("rewardType 须为 wallet / wine_qualify")
        reward = {
            "rewardId": await self.promo_repo.next_reward_id(),
            "memberId": member_id,
            "rewardType": reward_type,
            "cycle": 0,  # 手动补发不计轮次
            "amount": 0,
            "status": "issued",
            "detail": detail,
            "createdAt": self._now(),
        }
        if reward_type == "wallet":
            amount = round(float(amount), 2)
            if amount <= 0:
                raise ValueError("钱包奖励金额须 > 0")
            reward["amount"] = amount
            await self.promo_repo.save_reward(reward)
            await self.wallet_service.deposit_reward(
                member_id, amount, description=detail)
        else:
            await self.promo_repo.save_reward(reward)
        return {"success": True, "reward": reward}

    @staticmethod
    def _now() -> str:
        from datetime import datetime
        return datetime.now(UTC).isoformat()

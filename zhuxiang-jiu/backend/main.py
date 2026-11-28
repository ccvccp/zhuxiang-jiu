"""
AI决策筹划模块(模块29·AI大脑中枢) FastAPI 后端入口
参照 OpenAPI 3.0 规范 ai-decision-module-29.openapi.json
6层架构: 感知→知识→决策→编排→执行→反馈
核心原则: 模型提动作,规则定执行(先Copilot后Agent)

架构分层(Phase 1 重构):
    main.py            → 仅 app 初始化 + 中间件 + 路由注册
    core/              → 横切关注点(config/auth/errors/helpers/locks)
    repositories/      → 数据访问层(Repository Pattern,共享 _mock_store)
    services/          → 业务逻辑层(锁/事务/规则校验)
    routes/            → HTTP 路由层(decision/system/business)

启动: uvicorn main:app --reload --port 8000
文档: http://localhost:8000/docs (Swagger UI)

测试兼容:
    from main import app, _mock_store  # 测试仍可直接修改状态
"""

import logging
import os
import time

try:  # 生产密钥统一放本目录 .env(不落服务注册表/不入发布镜像)
    from dotenv import load_dotenv

    load_dotenv(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env"))
except ImportError:  # 未装 python-dotenv 的精简环境保持原行为
    pass

from fastapi import FastAPI, Request, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles

from core.auth_middleware import JWTAuthMiddleware
from core.api_key_middleware import ApiKeyMiddleware
from core.security_gateway import SecurityGatewayMiddleware
from routes.security_routes import register_security_routes
from routes.api_manager_routes import register_api_manager_routes
from routes.trust_value_routes import register_trust_value_routes
from routes.ai_governance_routes import register_ai_governance_routes
from routes.xiaozhu_routes import register_xiaozhu_routes
from core.config import ALLOW_HEADERS, ALLOW_METHODS, CORS_ORIGINS
from core.errors import register_exception_handlers
from core.helpers import uptime
from core.locks import close_redis_client, _get_lock_mode
from repositories.store import _mock_store
from routes import (
    register_business_routes,
    register_decision_routes,
    register_system_routes,
    register_member_routes,
    register_order_routes,
    register_product_routes,
    register_finance_routes,
    register_agent_routes,
    register_wallet_routes,
    register_payment_routes,
    register_logistics_routes,
    register_groupbuy_routes,
    register_citystore_routes,
    register_points_routes,
    # 新增14模块
    register_credit_routes,
    register_activity_routes,
    register_traffic_routes,
    register_message_routes,
    register_chat_routes,
    register_chat_ws_routes,  # 聊天 WebSocket 实时通道(P2)
    register_ad_routes,
    register_cooperation_routes,
    register_agreement_routes,
    register_recycle_routes,
    register_trace_routes,
    register_compliance_routes,
    register_location_routes,
    register_admin_routes,
    register_venue_routes,
    register_designated_driving_routes,  # 免费代驾域(P2)
    register_monitor_routes,
    register_maintenance_routes,
    # 智能后台管理模型(74号·IBMS 巡检总线+LLM 诊断)
    register_ibms_routes,
    # 硬件资源智能模型(81号·HRM 水位三档+批任务闸门+容量建议书)
    register_hrm81_routes,
    register_voice82_routes,
    register_voice83_routes,
    # 全域会员智能增长(80号·分享积分轨+新人礼)
    register_growth80_routes,
    # 用户认证模块
    register_auth_routes,
    # 推广码矩阵模块
    register_promotion_routes,
    # 顺手赚钱模块
    register_pocket_routes,
    # 网站图标智能管理模块
    register_site_theme_routes,
    # 权限AI智能管理模块
    register_perm_routes,
    # 产品溯源管理模块
    register_trace_prod_routes,
    # 客服工单模块
    register_ticket_routes,
    # AI智能管理模块(角色经济中枢)
    register_role_routes,
    # AI智能自动引流模块
    register_attract_routes,
    # 智能知识库训练模型
    register_knowledge_routes,
    # 数字人直播弹幕QA(复用 knowledge RAG 规则轨)
    register_live_qa_routes,
    # MCP 只读工具面(小竹蓝图 P4-⑧: FC 注册表零隐私子集
    # 包标准 MCP 协议, off 默认+Token 强制)
    register_mcp_routes,
    # AI智能中枢模块(35号·全站AI大模型总调度)
    register_hub_routes,
    # 限时秒杀模块
    register_flashsale_routes,
    # AI 语义评分层(v7.2)
    register_ai_scoring_routes,
    # AI 语义评分层·第二批(v7.3)
    register_ai_scoring_ext_routes,
    # AI 语义评分层·第三批(v7.4)
    register_ai_scoring_auth_routes,
    # AI 自学习层路由(v7.5)
    register_ai_learning_routes,
    # AI智能推广模块(36号·热点雷达+GLM-5.3 Agent内容工厂)
    register_promo_routes,
    # 站内内容社区(蓝图近期项③·sv73 产物站内化 feed+商品挂载+UGC 评测)
    register_community_routes,
    register_zy_routes,
    # 智法·AI智能法务大模型(24号合规模块升级更名·产销法一体化)
    register_zf_routes,
    # 智运·AI智能物流大模型(物流接口管理模块升级更名·智能调度中枢)
    register_zw_routes,
    register_zs_routes,
    # 智图·AI智能地图大模型(位置地图模块升级更名·全域角色时空服务中枢)
    register_zt_routes,
    # 智单·AI智能订单大模型(订单管理模块升级·订单智能中枢)
    register_zd_routes,
    # 智客·AI智能会员大模型(会员管理模块升级·会员智能运营中枢)
    register_zk_routes,
    # 信值臻选68号·平台化升级(P6店铺/P7铺货 + P8购物/P9结算)
    register_xinzhi_shop_routes,
    register_xinzhi_trade_routes,
    # AI智能网站同盟模块(37号·酒水不分家商户同盟平台)
    register_alliance_routes,
    # AI智能产品管理模块(38号·权限审核×上下架×图片设计更换)
    register_pdm_routes,
    # AI智能网站入口管理模块(39号·AI自适应认证+扫码登录+设备指纹)
    register_entry_routes,
    # 平台流量DV博主模块(40号·博主雷达+三段式跟随+归因闭环)
    register_blogger_routes,
    # AI智能代驾模块(41号·满额赠券+司机资格审查+三轨派单)
    register_ride_routes,
    # AI无感开票模块(42号·抬头簿+决策评分+自动开具/红冲)
    register_invoice_routes,
    # AI智能叫帮模块(67号·信值互助网络: 公益100%/有偿10%双轨+LBS大厅)
    register_help_routes,
    # 竹韵·智衡·竹奕酒智能大模型(75号·工艺宪法守门+知识内核+韧性推演)
    register_zyh_routes,
    # 织智·Synapse-Weave智能大模型(76号·双师织机融合+热点人格化+织补进化)
    register_synapse_routes,
    # 竹鉴·BambooVerify智能大模型(77号·质检典藏+引证问答+规格比对)
    register_zjian_routes,
    # 竹智·Arch-Agent 架构大脑(MVP: 灰度态势只读汇聚+竹林隐喻态)
    register_arch_routes,
    # 时空情景感知模块(P0: IP 城市解析+天气+代理权益+情景问候)
    register_scene_routes,
    # 持久化 Agent 控制面(严格管理员会话与数据库 RBAC)
    register_agent_control_routes,
)

# Hive 任务平台接入(57章 双入口·入口 B): 站点侧统一出站客户端 +
# 五端点(health/review/task/summarize/callback)。出站一律走
# services/hive_client.py, 业务代码禁止直接拼 httpx(57章 P1197)。
from routes.hive_routes import register_hive_routes

__all__ = ["app", "_mock_store"]


# ============================================================
#  FastAPI 应用初始化
# ============================================================

logger = logging.getLogger(__name__)

app = FastAPI(
    title="AI决策筹划模块（模块29·AI大脑中枢）API",
    description=(
        "6层架构(感知→知识→决策→编排→执行→反馈)·"
        "双维服务角色与模块·"
        "核心原则: 模型提动作,规则定执行(先Copilot后Agent)\n\n"
        "参照: Microsoft Copilot / 阿里AI中台 / Gartner超自动化 / "
        "KPMG全栈AI / 腾讯AI×数据中台"
    ),
    version="1.0.0",
    openapi_tags=[
        {"name": "感知层", "description": "数据采集·事件流·实时指标(28模块)"},
        {"name": "知识层", "description": "AI智能知识中枢: RAG+组织记忆+语义图谱"},
        {"name": "决策层", "description": "策略筹划·预测推演·治理决策·风控决策"},
        {"name": "编排层", "description": "跨域工作流编排·能力路由·插件池"},
        {"name": "执行层", "description": "角色决策助理(Copilot→Agent)"},
        {"name": "反馈层", "description": "反馈闭环·复盘优化"},
        {"name": "系统", "description": "健康检查·模式切换"},
        {"name": "代理商服务", "description": "代理商升级/降级/区域认领"},
        {"name": "交易服务", "description": "订单结算提交"},
        {"name": "供应链服务", "description": "库存扣减/回补"},
        {"name": "仓储服务", "description": "入库/出库/盘点/库位优化/预测"},
        {"name": "会员服务", "description": "注册/登录/资料/等级/积分/收货地址"},
        {"name": "订单服务", "description": "订单创建/查询/状态流转/售后退款/评价/超时"},
        {"name": "产品展示", "description": "分类导航/产品列表/搜索/详情/热销/主推/评价"},
        {"name": "财务管理", "description": "凭证/发票/税务/对账/付款/财务报表"},
        {"name": "钱包盈利", "description": "钱包开通/充值/提现/消费返利/收益/定期/奖品"},
        {"name": "收款管理", "description": "支付/退款/付款/回调/幂等/对账"},
        {"name": "物流接口管理", "description": "物流下单/轨迹追踪/月结对账/状态机"},
        {"name": "团购模块", "description": "SVIP团购/阶梯折扣/申请审核/状态流转"},
        {"name": "市级网店模块", "description": "SVIP开店/城市独占/月度考核/三档折扣/状态机"},
        {"name": "会员积分模块", "description": "签到/消费返分/积分抵现/过期处理"},
        {"name": "信用管理模块", "description": "竹信分/5级信用等级/先享后付额度"},
        {"name": "活动管理模块", "description": "8类活动/报名/擂台赛/状态机"},
        {"name": "流量管理模块", "description": "多平台引流/推广员裂变/佣金计算"},
        {"name": "信息管理模块", "description": "站内信/短信/邮件/模板/批量推送"},
        {"name": "AI客服模块", "description": "AI会话/人工转接/知识库/满意度"},
        {"name": "广告管理模块", "description": "广告CRUD/广告位/投放策略/审核"},
        {"name": "合作接口模块", "description": "合作申请/审核/协议/分级/状态流转"},
        {"name": "条款协议模块", "description": "条款版本/用户同意/角色协议"},
        {"name": "老酒兑换模块", "description": "估价/回收/兑换新酒/状态流转"},
        {"name": "双码追溯模块", "description": "箱码/生命码/扫码追溯/防窜货"},
        {"name": "合规监控模块", "description": "规则管理/违规检测/预警/处罚/申诉"},
        {"name": "位置地图模块", "description": "LBS定位/附近搜索/地理围栏"},
        {"name": "后台管理模块", "description": "管理员/角色权限/操作日志/系统配置"},
        {"name": "酒店酒吧模块", "description": "合作商/场地/铺货/分级/佣金结算"},
        {"name": "AI智能监控模块", "description": "监控指标采集/告警/故障/仪表盘/健康检查"},
        {"name": "AI智能维护模块", "description": "维护任务/健康检查/故障自愈/性能优化/一键巡检"},
        {"name": "推广码矩阵模块", "description": "专属推广码/矩阵绑定/两级奖励/奖励余额购物/领酒发货"},
        {"name": "AI智能中枢模块(35)", "description": "统一AI智能入口/多模态输入(文字语音图片)/意图路由/能力注册表编排/AI训练治理"},
    ],
)


# ============================================================
#  中间件 + 异常处理 + 路由注册
# ============================================================

# JWT 认证中间件(内层: 校验 Token 并注入身份头)
# 注意: 先于 CORS 添加, 使 CORS 位于外层(预检请求由 CORS 直接响应,
# 认证错误响应也会带上 CORS 头)
app.add_middleware(JWTAuthMiddleware)

# 44号 API Key 消费方凭证网关(默认 off 全直通, API_MANAGER_MODE=on 开启)
# 挂载次序(后添加者在外层): CORS(最外) → SecurityGateway → ApiKey(44号)
#   → JWT(最内)——ApiKey 先于 JWTAuth 注入身份(Key 面双头校验通过后
#   inject_identity, compat 模式无 Authorization 头时透传注入值)
app.add_middleware(ApiKeyMiddleware)

# 43号安全网关中间件(中层层: 攻击请求在鉴权层之前被评分拦截)
# 挂载次序(后添加者在外层): CORS(最外) → SecurityGateway → JWT(最内)
# P0 默认 observe 灰度(只留痕不处置), SECURITY_ENFORCE_LEVEL=enforce 生效
app.add_middleware(SecurityGatewayMiddleware)

app.add_middleware(
    CORSMiddleware,
    allow_origins=CORS_ORIGINS,
    allow_credentials=True,
    allow_methods=ALLOW_METHODS,
    allow_headers=ALLOW_HEADERS,
)

register_exception_handlers(app)
register_decision_routes(app)
register_system_routes(app)
register_business_routes(app)
register_member_routes(app)
register_order_routes(app)
register_product_routes(app)
register_finance_routes(app)
register_agent_routes(app)
# 超级会员智能库(营销卡制叠加层: 银卡/金卡/黑金+标签+生命周期)
from routes.mtier_routes import register_mtier_routes
register_mtier_routes(app)
register_wallet_routes(app)
register_payment_routes(app)
register_logistics_routes(app)
register_groupbuy_routes(app)
register_citystore_routes(app)
register_points_routes(app)
# 新增14模块
register_credit_routes(app)
register_activity_routes(app)
register_traffic_routes(app)
register_message_routes(app)
register_chat_routes(app)
register_chat_ws_routes(app)  # 聊天 WebSocket 实时通道(P2: 15 事件)
register_ad_routes(app)
register_cooperation_routes(app)
register_agreement_routes(app)
register_recycle_routes(app)
register_trace_routes(app)
register_compliance_routes(app)
register_location_routes(app)
register_admin_routes(app)
register_venue_routes(app)
register_designated_driving_routes(app)  # 免费代驾域(P2: 合作商消费≥1瓶→30km内代付¥200)
register_monitor_routes(app)
register_maintenance_routes(app)
register_ibms_routes(app)
register_hrm81_routes(app)
register_voice82_routes(app)
register_voice83_routes(app)
register_growth80_routes(app)
register_auth_routes(app)
register_promotion_routes(app)
register_pocket_routes(app)
register_site_theme_routes(app)
register_perm_routes(app)
register_trace_prod_routes(app)
register_ticket_routes(app)
register_role_routes(app)
register_attract_routes(app)
register_knowledge_routes(app)
register_live_qa_routes(app)
# Self-Play 对抗压测(小竹蓝图 P4-10 第二批: 红队模板六类×现有防线
# ×确定性判定; 两端点均 admin——对抗结果只留痕+告警管理员)
from routes.selfplay_routes import register_selfplay_routes
register_selfplay_routes(app)
# MCP 只读工具面(小竹蓝图 P4-⑧: POST /mcp off 默认+Token 强制,
# 白名单=零隐私只读子集三重交集; 与商城蓝图 V4.0 汇合项)
register_mcp_routes(app)
register_hub_routes(app)
register_flashsale_routes(app)
register_ai_scoring_routes(app)
register_ai_scoring_ext_routes(app)
register_ai_scoring_auth_routes(app)
register_ai_learning_routes(app)
# AI智能推广模块(36号)
register_promo_routes(app)
# 站内内容社区(蓝图近期项③: sv73 产物站内化 feed+商品挂载+UGC 评测)
register_community_routes(app)
# 智启元·AI智能财务大模型(财务管理模块升级更名)
register_zy_routes(app)
# 智法·AI智能法务大模型(24号合规模块升级更名·产销法一体化)
register_zf_routes(app)
# 智运·AI智能物流大模型(物流接口管理模块升级更名·智能调度中枢)
register_zw_routes(app)
# 智搜·AI智能搜索引擎大模型(全站统一智能入口·意图/合规/多路检索)
register_zs_routes(app)
register_zt_routes(app)
# 智单·AI智能订单大模型(订单管理模块升级)
register_zd_routes(app)
# 智客·AI智能会员大模型(会员管理模块升级)
register_zk_routes(app)
# 信值臻选68号·平台化升级(P6-P9)
register_xinzhi_shop_routes(app)
register_xinzhi_trade_routes(app)
# AI智能网站同盟模块(37号)
register_alliance_routes(app)
# AI智能产品管理模块(38号)
register_pdm_routes(app)
# AI智能网站入口管理模块(39号)
register_entry_routes(app)
# 平台流量DV博主模块(40号)
register_blogger_routes(app)
# AI智能代驾模块(41号)
register_ride_routes(app)
# AI无感开票模块(42号)
register_invoice_routes(app)
register_help_routes(app)
# 竹韵·智衡·竹奕酒智能大模型(75号)
register_zyh_routes(app)
register_synapse_routes(app)
register_zjian_routes(app)
register_arch_routes(app)
# 时空情景感知模块(P0: IP 城市解析+天气+代理权益+情景问候)
register_scene_routes(app)
register_agent_control_routes(app)
# Hive 任务平台接入(57章: 双入口入口 B——三灰度开关默认 off)
register_hive_routes(app)
register_security_routes(app)
# AI智能API管理模块(44号)
register_api_manager_routes(app)
# 信值模块(45号)
register_trust_value_routes(app)
# AI治理与合规中枢(46号)
register_ai_governance_routes(app)
# 信值验真风控模块(47号)
from routes.trust_risk_routes import register_trust_risk_routes
register_trust_risk_routes(app)
# 小竹智能语音中枢(48号)
register_xiaozhu_routes(app)
# 小竹可信知识图谱(51号)
from routes.kg51_routes import register_kg51_routes
register_kg51_routes(app)
# 小竹语音可用性评估引擎(52号)
from routes.us52_routes import register_us52_routes
register_us52_routes(app)
# 小竹智能登录引擎(53号)
from routes.login53_routes import register_login53_routes
register_login53_routes(app)
# 小竹登录引擎大模型(54号)
from routes.login54_routes import register_login54_routes
register_login54_routes(app)

from routes.qr55_routes import register_qr55_routes
register_qr55_routes(app)

from routes.aiup56_routes import register_aiup56_routes
register_aiup56_routes(app)

# AI智能知识库(57号)
from routes.kb57_routes import register_kb57_routes
register_kb57_routes(app)

# AI智能优化意图识别(58号)
from routes.ii58_routes import register_ii58_routes
register_ii58_routes(app)

# AI智能服务编排(59号)
from routes.ii59_routes import register_ii59_routes
register_ii59_routes(app)

# AI智能后台管理(63号)
from routes.ab63_routes import register_ab63_routes
register_ab63_routes(app)

# AI智能支付管理(60号)
from routes.pay60_routes import register_pay60_routes
register_pay60_routes(app)

# AI智能支付大模型(69号 P0 认知中枢底座)
from routes.pay69_routes import register_pay69_routes
register_pay69_routes(app)

# AI智能二维码大模型(70号 P0 码语义中枢)
from routes.qr70_routes import register_qr70_routes
register_qr70_routes(app)

# AI智能支付端口大模型(71号 P0 端口中枢底座)
from routes.pay71_routes import register_pay71_routes
register_pay71_routes(app)

# AI智能自动引流大模型(72号 P1 感知跃迁)
from routes.attract72_routes import register_attract72_routes
register_attract72_routes(app)

# AI智能会员体验大模型(73号 P1 视野与唤醒)
from routes.member73_routes import register_member73_routes
register_member73_routes(app)

# 短视频智能模型(73号sv P0 分镜剧本引擎)
from routes.sv73_routes import register_sv73_routes
register_sv73_routes(app)

# 网站自研Agent中枢(75号 P0 编排闭环——用户方案《开发阶段的
# 技术方案》: Orchestrator+模型网关+执行日志, 长在 llm_client 上)
from routes.agent75_routes import register_agent75_routes
register_agent75_routes(app)

# 短剧引流智能模型(76号 DP0 剧集编排层)
from routes.drama76_routes import register_drama76_routes
register_drama76_routes(app)

# 短剧智能生产工厂(84号 P0 连续剧本引擎——外部方案甄别后
# 真缺口: 多集 bible+节拍表+多角色分镜, 供 76号消费端引流)
from routes.drama84_routes import register_drama84_routes
register_drama84_routes(app)

# 短剧智能研判引擎(85号, 2026-10-12 外部方案《短剧智能数据搜集
# 预判决策大模型》工程化落地: 采集(mock 源)→清洗标签→知识库四库
# →爆款指数→改编A/B→对接84号生成→回流进化; 为本站引流服务)
from routes.drama85_routes import register_drama85_routes
register_drama85_routes(app)

# NexusFlow智枢·流 AI智能全域发布大模型(74号 P1 规则中枢)
from routes.nexus74_routes import register_nexus74_routes
register_nexus74_routes(app)

# 抖音开放平台对接(2026-10-17 入驻收口: 小程序「竹香酒馆」
# access_token 生命周期 + OpenAPI 骨架; 视频发布待能力开通)
from routes.douyin_routes import register_douyin_routes
register_douyin_routes(app)

# 合规引流钩子Agent(86号 P0, 2026-10-18 外部方案甄别落地:
# 真缺口=C端留资表+用户级24h频控+渠道码归因; 意图/合规闸/Agent
# 编排复用既有件; 载体=小程序竹香酒馆 webview 内 H5)
from routes.hook86_routes import register_hook86_routes
register_hook86_routes(app)

# 小竹合规引擎运营后台(2026-10-04 用户方案二期: 规则CRUD/
# 白名单豁免/命中打标闭环/发布热更/测试沙箱)
from routes.guardrail_admin_routes import (
    register_guardrail_admin_routes)
register_guardrail_admin_routes(app)

# AI智能系统升级决策(61号)
from routes.dm61_routes import register_dm61_routes
register_dm61_routes(app)

# AI智能无形资产估值(62号)
from routes.av62_routes import register_av62_routes
register_av62_routes(app)
from routes.xx64_routes import register_xx64_routes
register_xx64_routes(app)
# 网店及商品AI智能管理(65号)
from routes.xx65_routes import register_xx65_routes
register_xx65_routes(app)
# 全站跨模块融合(批次七: 跨模块红队向量)
from routes.crossmodule_routes import register_crossmodule_routes
register_crossmodule_routes(app)
# AI智能工程师大模块(66号: 全站运维中枢×角色护航引擎)
from routes.xx66_routes import register_xx66_routes
register_xx66_routes(app)
# 雷达2.0 全网实时价值侦测中枢(40号 P7a: 感知与聚合)
from routes.radar_routes import register_radar_routes
register_radar_routes(app)
# 信值·臻选购物平台(68号 P0: 信值账户聚合层)
from routes.xinzhi_routes import register_xinzhi_routes
register_xinzhi_routes(app)
# DPO 偏好对数据面(小竹蓝图 P4-10 第一批: S1/S2/S4 三源归集+
# 人工评审环常闭+stats; 归集只产 pending, approved 必经人工)
from routes.dpo_routes import register_dpo_routes
register_dpo_routes(app)
# 心境·酒签公开端点(首页 Agent AI 模块① 轻量版: 游客心境→RAG 酒签)
from routes.mood_routes import register_mood_routes
register_mood_routes(app)
# 一句话开店向导(同盟商城 Agent 方案: 想法→开店方案→入盟申请)
from routes.store_wizard_routes import register_store_wizard_routes
register_store_wizard_routes(app)
# 进化观测面(编年史/陈酿指数/Elo 角斗场, 生态地图短板补齐)
from routes.evolution_routes import register_evolution_routes
register_evolution_routes(app)
# 代码BUG及代码错误修复Agent 观测面(全 GET: 学习回路/进化准确率/回滚台账;
# 发布与回滚是决策动作, 刻意不暴露 HTTP 端点, 只由本机脚本/计划任务触发)
from routes.bugfix_routes import register_bugfix_routes
register_bugfix_routes(app)
# 多模态文档解析观测面(全 GET: 能力探测/解析台账/知识镜像/落库降级;
# 解析是分钟级重活, 刻意不暴露 POST /parse, 只由 omni_gateway 适配层与
# Ensemble 示例脚本进程内直调)
from routes.document_parser_routes import register_document_parser_routes
register_document_parser_routes(app)
# PG 运维自治回路 HTTP 面(20 个 GET 观测面 + 2 个写端点: Alertmanager 回调与
# L1 人工审批; 执行动作刻意不暴露端点——Executor 按自己的 tick 读已批准行,
# "谁批准了谁就顺手执行了"会让审计链断掉)
from routes.pgops_routes import register_pgops_routes
register_pgops_routes(app)


# ============================================================
# 静态媒体服务(35号 AI Hub P3: /media/voice|image/xxx, 本地卷持久化)
# ============================================================

_MEDIA_ROOT = os.environ.get(
    "HUB_MEDIA_DIR",
    os.path.join(os.path.dirname(os.path.abspath(__file__)), "media"))
for _sub in ("voice", "image"):
    os.makedirs(os.path.join(_MEDIA_ROOT, _sub), exist_ok=True)
app.mount("/media", StaticFiles(directory=_MEDIA_ROOT), name="media")


# ============================================================
# 生命周期管理: startup 启动后台调度 / shutdown 时关闭 Redis 连接
# ============================================================

_agent_control_lifecycle = None


@app.on_event("startup")
async def _on_startup():
    """应用启动时拉起后台调度任务(幂等, 环境开关可控)"""
    # P0 安全加固: JWT 密钥防线——strict 生产模式下禁止静默回退公开默认值。
    # 默认值硬编码在 core/auth.py 源码里, 未注入 JWT_SECRET 时任何人
    # 都能用它伪造含 role=admin 的合法令牌穿透鉴权。
    from core.auth import DEFAULT_JWT_SECRET
    from core.auth_middleware import get_auth_mode
    _jwt_secret = os.environ.get("JWT_SECRET", "")
    if get_auth_mode() == "strict" and (
            not _jwt_secret or _jwt_secret == DEFAULT_JWT_SECRET):
        raise RuntimeError(
            "JWT_SECRET 未注入或仍为公开默认值: strict 模式拒绝启动 "
            "(生产必须往服务运行环境注入强随机密钥, 如 openssl rand -hex 32; "
            "Windows/nssm 用 nssm set <svc> AppEnvironmentExtra, "
            "Linux 容器用 env_file 如 /opt/zhuxiang/.env)")
    if not _jwt_secret or _jwt_secret == DEFAULT_JWT_SECRET:
        logger.warning("JWT_SECRET 未设置, 回退开发默认密钥(仅限开发环境)")
    # P4.1 部署加固: LLM 各轨开关状态日志(密钥遗漏/静默回退即时可见)
    from services.llm_client import log_feature_status
    log_feature_status()
    # AI 自学习调度(v7.6, AI_LEARNING_AUTO=off 可关闭)
    from services.ai_learning_scheduler import start_scheduler as start_ai_learning
    start_ai_learning()
    # 订单超时自动处理(P1-13, ORDER_TIMEOUT_AUTO=off 可关闭)
    from services.order_timeout_scheduler import start_scheduler as start_order_timeout
    start_order_timeout()
    # 支付单超时自动关闭(05号收款 P2-4, PAY_EXPIRE_AUTO=off 可关闭)
    from services.payment_expire_scheduler import start_scheduler as start_payment_expire
    start_payment_expire()
    # 知识库质量进化调度(P2, KNOWLEDGE_QUALITY_AUTO=off 可关闭)
    from services.knowledge_quality_scheduler import (
        start_scheduler as start_knowledge_quality)
    start_knowledge_quality()
    # 知识库自动抓取调度(2026-10-02 补齐"自动智能获取"链路,
    # KNOWLEDGE_CRAWL_AUTO=off 可关闭; 种子源白名单制)
    from services.knowledge_crawl_scheduler import (
        start_scheduler as start_knowledge_crawl)
    start_knowledge_crawl()
    # 城市门店月度考核(P1-10, CITYSTORE_ASSESSMENT_AUTO=off 可关闭)
    from services.citystore_assessment_scheduler import (
        start_scheduler as start_citystore_assessment)
    start_citystore_assessment()
    # 36号·AI智能推广: 热点雷达 + 发布出队 + 进化回归
    # (PROMO_RADAR_AUTO/PROMO_PUBLISH_AUTO/PROMO_EVOLUTION_AUTO=off 可关闭)
    from services.promo_scheduler import (
        start_radar_scheduler, start_publish_scheduler,
        start_evolution_scheduler)
    start_radar_scheduler()
    start_publish_scheduler()
    start_evolution_scheduler()
    # 37号·AI智能网站同盟: T+1 结算(ALLIANCE_SETTLE_AUTO=off 可关闭)
    from services.alliance_settle_scheduler import start_scheduler as start_alliance_settle
    start_alliance_settle()
    # 37号·同盟大模型治理层: 护栏实测自动巡检(ALLIANCE37_GUARD_AUTO=off 可关闭)
    from services.alliance_guard_scheduler import start_scheduler as start_alliance_guard
    start_alliance_guard()
    # 65号·网店及商品大模型: 护栏指标自动巡检
    # (XX65_GUARD_AUTO=off 可关闭, 默认 on——护栏是保护机制)
    from services.xx65_scheduler import start_guard_loop as start_xx65_guard
    start_xx65_guard()
    # 小竹·智能语音大模型: 护栏指标自动巡检
    # (XXIAOZHU_GUARD_AUTO=off 可关闭, 默认 on——护栏是保护机制)
    from services.xiaozhu_scheduler import start_guard_loop as start_xiaozhu_guard
    start_xiaozhu_guard()
    # 小竹 P4: 语音数据周报(周一 08:00 后自动生成+管理员站内信,
    # XXIAOZHU_WEEKLY_AUTO=off 可关闭)
    from services.xiaozhu_scheduler import start_weekly_loop
    start_weekly_loop()
    # 钱包盈利大模型: 护栏指标自动巡检
    # (WALLET_GUARD_AUTO=off 可关闭, 默认 on——护栏是保护机制)
    from services.wallet_scheduler import start_guard_loop as start_wallet_guard
    start_wallet_guard()
    # 信用管理大模型: 护栏指标自动巡检
    # (CREDIT_GUARD_AUTO=off 可关闭, 默认 on——护栏是保护机制)
    from services.credit_scheduler import start_guard_loop as start_credit_guard
    start_credit_guard()
    # 智启元·AI智能财务大模型: 每日异常/资金/税务风险扫描
    # (ZY_SCAN_AUTO=on 且 ZY_MODE != off 时启动, 引擎活化)
    from services.zy_scan_scheduler import start_scan_loop as start_zy_scan
    start_zy_scan()
    # 智单·AI智能订单大模型: 每日体检/异常订单/三检测器扫描
    # (ZD_SCAN_AUTO=on 且 ZD_MODE != off 时启动, 引擎活化)
    from services.zd_scan_scheduler import start_scan_loop as start_zd_scan
    start_zd_scan()
    # 智客·AI智能会员大模型: 每日流失预警/唤醒建议/三检测器扫描
    # (ZK_SCAN_AUTO=on 且 ZK_MODE != off 时启动, 引擎活化)
    from services.zk_scan_scheduler import start_scan_loop as start_zk_scan
    start_zk_scan()
    # 无感复购预测(蓝图近期项②): 每日建议书扫描留痕(R1/R2 观察闭环)
    # (REPURCHASE_SCAN_AUTO=on 且 REPURCHASE_PUSH_MODE != off 时启动,
    #  默认 off 零行为变化; 建议书永不自动发送, 派发须管理员人工确认)
    from services.repurchase_scan_scheduler import (
        start_scan_loop as start_repurchase_scan)
    start_repurchase_scan()
    # DPO 偏好对归集(小竹蓝图 P4-10 第一批): 定时批量三源配对留痕
    # (DPO_COLLECT_AUTO=on 才启动, 默认 off 零行为变化;
    #  归集只产 pending, approved 必经管理员评审环)
    from services.dpo_collect_scheduler import (
        start_collect_loop as start_dpo_collect)
    start_dpo_collect()
    # Self-Play 对抗压测(小竹蓝图 P4-10 第二批): 定时批量红蓝对抗轮
    # (SELFPLAY_MODE=on 才启动, 默认 off 零行为变化; 判定器纯规则
    #  零 LLM, A1-A5 失守走安全告警/A6 走缺口登记 L2 闭环)
    from services.selfplay_scheduler import (
        start_scheduler as start_selfplay)
    start_selfplay()
    # 智码·AI智能二维码大模型: 每日愉悦度健康/免疫监控/码域快照扫描
    # (QR70_SCAN_AUTO=on 且 QR70_MODE != off 时启动, 引擎活化)
    from services.qr70_scan_scheduler import start_scan_loop as start_qr70_scan
    start_qr70_scan()
    # 信值大模型(45/68号): 每日申诉反馈回流/学习批处理/主体分布扫描
    # (TRUST45_SCAN_AUTO=on 且 TRUST45_MODE != off 时启动, 引擎活化)
    from services.trust45_scan_scheduler import start_scan_loop as start_trust45_scan
    start_trust45_scan()
    # 智图·AI智能地图大模型: 护栏指标自动巡检
    # (ZT_GUARD_AUTO=off 可关闭, 默认 on——护栏是保护机制)
    from services.zt_map_scheduler import start_guard_loop as start_zt_map_guard
    start_zt_map_guard()
    # 智能产品管理大模型: 护栏指标自动巡检
    # (PDM_GUARD_AUTO=off 可关闭, 默认 on——护栏是保护机制)
    from services.pdm_scheduler import start_guard_loop as start_pdm_guard
    start_pdm_guard()
    # 条款协议大模型: 护栏指标自动巡检
    # (AGREEMENT_GUARD_AUTO=off 可关闭, 默认 on——护栏是保护机制)
    from services.agreement_scheduler import start_guard_loop as start_agreement_guard
    start_agreement_guard()
    # 图标主题大模型: 护栏指标自动巡检
    # (SITE_THEME_GUARD_AUTO=off 可关闭, 默认 on——护栏是保护机制)
    from services.site_theme_scheduler import start_guard_loop as start_site_theme_guard
    start_site_theme_guard()
    # AI智能叫帮大模型(67号): 护栏指标自动巡检
    # (HELP_GUARD_AUTO=off 可关闭, 默认 on——护栏是保护机制)
    from services.help_scheduler import start_guard_loop as start_help_guard
    start_help_guard()
    # 智能后台管理模型(74号·IBMS): 巡检总线定时编排
    # (IBMS_PATROL_AUTO=off 可关闭, 默认 off——与 IBMS_PATROL_MODE
    #  双闸: 调度挂载+MODE 门槛, 分段铁律见 ibms_patrol_scheduler)
    from services.ibms_patrol_scheduler import start_scheduler as start_ibms_patrol
    start_ibms_patrol()
    # 80号 v2-E3·Escrow 延迟结算调度器(GROWTH_ESCROW_AUTO=off 可关闭,
    # 默认 off——与 referralEscrowEnabled 双闸, 存量 pending 可经
    # admin/escrows/settle 手动结算)
    from services.growth80_escrow_scheduler import (
        start_scheduler as start_growth80_escrow,
    )
    start_growth80_escrow()
    # 硬件资源智能模型(81号·HRM): 水位周期评估+批任务闸门决策
    # (HRM81_AUTO=off 可关闭, 默认 off——与 HRM81_MODE 双闸,
    # 分段铁律见 hrm81_scheduler)
    from services.hrm81_scheduler import start_scheduler as start_hrm81
    start_hrm81()
    # 82号·小竹对话逻辑学习进化: 信号离线采集(VOICE82_SIGNALS_AUTO
    # =off 可关闭, 默认 off——零侵入扫已结束会话幂等落信号)
    from services.voice82_evolution_service import (
        start_signals_scheduler,
    )
    start_signals_scheduler()
    # 40号·平台流量DV博主: 作品雷达 + 发布出队 + 学习回流(BLOGGER_RADAR_AUTO/BLOGGER_PUBLISH_AUTO/BLOGGER_LEARNING_AUTO=off 可关闭)
    # + 雷达2.0采集评分/引擎学习回流(2026-10-03 检查升级补齐,
    #   BLOGGER_RADAR2_AUTO/BLOGGER_ENGINE_LEARNING_AUTO=off 可关闭)
    from services.blogger_scheduler import (
        start_radar_scheduler as start_blogger_radar,
        start_publish_scheduler as start_blogger_publish,
        start_learning_scheduler as start_blogger_learning,
        start_radar2_scheduler as start_blogger_radar2,
        start_engine_learning_scheduler as start_blogger_el)
    start_blogger_radar()
    start_blogger_publish()
    start_blogger_learning()
    start_blogger_radar2()
    start_blogger_el()
    # 限时秒杀: 支付超时批量取消+回补(FLASHSALE_EXPIRE_AUTO=off
    # 可关闭; 2026-10-04 检查升级补齐——原仅手动端点无心跳)
    from services.flashsale_scheduler import (
        start_scheduler as start_flashsale_expire)
    start_flashsale_expire()
    # 顺手赚钱: 日度巡检(POCKET_SCAN_AUTO=off 可关闭; 2026-10-04
    # 检查升级补齐——原纯请求驱动零调度, 存续奖到期无人知晓)
    from services.pocket_scheduler import (
        start_scheduler as start_pocket_scan)
    start_pocket_scan()
    # 74号·NexusFlow 发布工作台: 日度巡检(NEXUS74_SCAN_AUTO=off
    # 可关闭; 2026-10-04 检查升级补齐——原零观测, 供给停摆 3 周
    # 无人知晓; 纯观测面不改发布铁律)
    from services.nexus74_scheduler import (
        start_scheduler as start_nexus74_scan)
    start_nexus74_scan()
    # 向量库三层架构·Agent 层定时体检(VECTORDB_AGENT_AUTO=off 可关闭;
    # 阶段二验收标准1"下一个定时周期内输出告警日志"的驱动源。
    # 未注入 hooks 时是纯本地空扫, 不开机、不出网)
    from services.vectordb_agent_scheduler import (
        start_scheduler as start_vectordb_agent)
    start_vectordb_agent()
    # 86号·留资保留期 TTL: 90天到期匿名化(HOOK86_TTL_AUTO 默认 on
    # ——隐私合规义务优先, 与观测类默认 off 惯例不同; P2 落地
    # 隐私文案"保留期90天"的自动化兑现)
    from services.hook86_scheduler import (
        start_scheduler as start_hook86_ttl)
    start_hook86_ttl()
    # 小竹合规引擎: 词库 seed(幂等)+热更新监听(Pub/Sub 即时
    # +60s 轮询兜底——补 reload 无调用点的洞, 2026-10-04)
    from repositories.guardrail_repository import (
        get_guardrail_repo as _gr_repo)
    try:
        await _gr_repo().ensure_seeded()
    except Exception as _exc:
        print(f"[startup] guardrail seed skip: {_exc}")
    from services.local_guardrail_service import (
        start_guardrail_listener, get_hit_logger)
    start_guardrail_listener()
    # 命中日志批量刷盘 worker(内存队列→定时/定量 pipeline 批量)
    get_hit_logger().start()
    # 阶段 1.5 资产(默认 off): Stream 消费者——多实例/kill -9
    # 零丢失; GUARDRAIL_STREAM_MODE=on 启用(见演进路线图)
    import os as _os
    if _os.environ.get(
            "GUARDRAIL_STREAM_MODE", "off"
    ).lower() in ("1", "on", "true"):
        from services.guardrail_stream_consumer \
            import HitLogStreamConsumer
        _stream_consumer = HitLogStreamConsumer()
        await _stream_consumer.start()
        print("[startup] guardrail stream consumer ON")
    # 41号·AI智能代驾: 学习回流(RIDE_LEARNING_AUTO=off 可关闭)
    from services.ride_scheduler import start_learning_scheduler as start_ride_learning
    start_ride_learning()
    # 43号·AI智能安全管理: UEBA基线日度重建+态势空窗评估
    # (SECURITY_SCHEDULER_MODE=on 开启, 默认 off)
    from services.security_scheduler import start_scheduler as start_security
    start_security()
    # 46号·AI治理与合规中枢: 档案健康日度巡检+新告警管理员触达
    # (AI_GOV_SCHEDULER_MODE=on 开启, 默认 off)
    from services.ai_governance_scheduler import start_scheduler as start_ai_gov
    start_ai_gov()
    # 50号·语音信值积分引擎: T+1 结算调度(L2/L3 pending
    # 聚合 → 45号 deposit 验真; VOICE50_SETTLE_MODE=on
    # 开启, 默认 off)
    from services.xiaozhu_voice50_scheduler import (
        start_scheduler as start_voice50_settle)
    start_voice50_settle()
    # 51号·小竹可信知识图谱: 日度巡检调度(三指标快照;
    # KG_INSPECT_MODE=on 开启, 默认 off)
    from services.kg51_scheduler import (
        start_scheduler as start_kg51_inspect)
    start_kg51_inspect()
    # 52号·小竹语音可用性评估引擎: 阈值告警日度调度
    # (五维基线+漂移告警当日同键去重;
    # US52_ALERT_MODE=on 开启, 默认 off)
    from services.us52_alert_scheduler import (
        start_scheduler as start_us52_alert)
    start_us52_alert()
    # 54号·小竹AI智能登录引擎大模型: 决策回流 T+1
    # 批次补标调度(LOGIN54_LEARN_MODE=on 开启, 默认 off)
    from services.login54_scheduler import (
        start_scheduler as start_login54_learn)
    start_login54_learn()
    # 55号·二维码AI智能管理: 决策回流 T+1 批次补标调度
    # (过期清扫+七类信号补标+指标快照; QR55_LEARN_MODE
    # =on 开启, 默认 off)
    from services.qr55_scheduler import (
        start_scheduler as start_qr55_learn)
    start_qr55_learn()
    # 56号·AI智能升级管理: 决策回流 T+1 补标调度
    # (七类信号+44号池双写; AIUP56_LEARN_MODE=on
    # 开启, 默认 off)
    from services.aiup56_scheduler import (
        start_scheduler as start_aiup56_learn)
    start_aiup56_learn()
    # 57号·AI智能知识库: 决策回流 T+1 补标调度
    # (六类信号+44号池双写+有效期检查;
    #  KB57_LEARN_MODE=on 开启, 默认 off)
    from services.kb57_scheduler import (
        start_scheduler as start_kb57_learn)
    start_kb57_learn()
    # 58号·AI智能优化意图识别: 决策回流 T+1 补标调度
    # (六类真值信号+44号池双写+高置信错误预警;
    #  II58_LEARN_MODE=on 开启, 默认 off)
    from services.ii58_scheduler import (
        start_scheduler as start_ii58_learn)
    start_ii58_learn()
    # 63号·AI智能后台管理: 决策回流+培训推送 T+1 调度
    # (六类终态信号+44号池双写+自动过审错误率预警
    #  +高频驳回点培训推送+7 日转化窗口;
    #  AB63_LEARN_MODE=on 开启, 默认 off)
    from services.ab63_scheduler import (
        start_scheduler as start_ab63_learn)
    start_ab63_learn()
    # 60号·AI智能支付管理: 支付回流+对账+预测 T+1 调度
    # (六类支付事件+44号池双写+对账批次差异检测
    #  +现金流预测缺口预警;
    #  PAY60_LEARN_MODE=on 开启, 默认 off)
    from services.pay60_scheduler import (
        start_scheduler as start_pay60_learn)
    start_pay60_learn()
    # 61号·AI智能系统升级决策: RLHF 反馈回流 T+1 调度
    # (七类终态信号+44号池双写+决策置信度
    #  校准预警;
    #  DM61_LEARN_MODE=on 开启, 默认 off)
    from services.dm61_scheduler import (
        start_scheduler as start_dm61_learn)
    start_dm61_learn()
    # 62号·AI智能无形资产估值: 验证回流+衰减结算 T+1 调度
    # (偏差三档信号+44号池双写 assessId 1:1 幂等
    #  +权重复审建议 46号+衰减批量结算;
    #  AV62_LEARN_MODE=on 开启, 默认 off)
    from services.av62_scheduler import (
        start_scheduler as start_av62_learn)
    start_av62_learn()
    # 13号·老酒兑换: 新酒议价 48h 无动作自动失效调度
    # (活跃态议价 updatedAt 超 48h → expired 终态
    #  +history 留痕+回流钩子; 幂等双保险;
    #  RECYCLE_NEG_EXPIRE_AUTO=off 关闭, 默认开启)
    from services.recycle_negotiation_scheduler import (
        start_scheduler as start_recycle_neg_expire)
    start_recycle_neg_expire()
    # P1·会员管理: 等级到期每日自动考核调度
    # (level≥2 到期考核: 保级/降一级+30天缓冲恢复;
    #  临期≤30天保级未达预警快照; 幂等;
    #  MEMBER_LEVEL_EXPIRE_AUTO=off 关闭, 默认开启)
    from services.member_level_scheduler import (
        start_scheduler as start_member_level_expire)
    start_member_level_expire()
    # 超级会员智能库: 日度评估调度(tier/lifecycle/auto标签;
    #  幂等刷新, 仅读 member 口径不回写; MTIER_AUTO=off 关闭)
    from services.mtier_scheduler import (
        start_scheduler as start_mtier_evaluate)
    start_mtier_evaluate()
    # 72号·AI智能自动引流: 健康度日度调度(三指标快照,
    # 越界自动冻结; 观测面动作, 红队/升档评估保持手动SOP;
    # ATTRACT72_HEALTH_AUTO=on 开启, 默认 off)
    from services.attract72_scheduler import (
        start_scheduler as start_attract72_health)
    start_attract72_health()

    # 66号·AI智能工程师: P5a 监控维护自动化(巡检 5min+对账 T+1,
    # XX66_SCAN_AUTO/XX66_RECON_AUTO 默认 off; 执行还须
    # XX66_MODE∈(shadow,assist)——决策面 off 语义同口径跳过)
    from services.xx66_scheduler import (
        start_scan_scheduler, start_recon_scheduler)
    start_scan_scheduler()
    start_recon_scheduler()

    # Agent 控制面调度双闸: 控制面与 AGENT_SCHEDULER_ENABLED 均显式启用才创建协程。
    # 引用保存在 app.state；默认配置不会构造 Database，也不会产生生产动作。
    global _agent_control_lifecycle
    from agent_control.lifespan import AgentControlLifecycle
    _agent_control_lifecycle = AgentControlLifecycle(app)
    await _agent_control_lifecycle.start()


@app.on_event("shutdown")
async def _on_shutdown():
    """应用关闭时清理资源(Redis 连接), 避免连接泄漏"""
    # Agent shutdown 顺序: 停止新领取→取消并等待安全点→Database.dispose。
    global _agent_control_lifecycle
    if _agent_control_lifecycle is not None:
        await _agent_control_lifecycle.stop()
        _agent_control_lifecycle = None
    logger.info("应用关闭中, 清理 Redis 连接...")
    # 停止后台调度任务
    from services.xx66_scheduler import stop_schedulers as stop_xx66_schedulers
    stop_xx66_schedulers()
    # 小竹合规引擎: 命中日志优雅刷盘(队列残留落库再退出)
    from services.local_guardrail_service import (
        get_hit_logger as _get_hit_logger)
    try:
        flushed = await _get_hit_logger().stop()
        logger.info(
            "guardrail hit logger flushed=%s", flushed)
    except Exception as _exc:
        logger.warning("hit logger stop: %s", _exc)
    from services.ai_learning_scheduler import stop_scheduler as stop_ai_learning
    from services.order_timeout_scheduler import stop_scheduler as stop_order_timeout
    stop_ai_learning()
    stop_order_timeout()
    # 知识库质量进化调度
    from services.knowledge_quality_scheduler import (
        stop_scheduler as stop_knowledge_quality)
    stop_knowledge_quality()
    # 知识库自动抓取调度
    from services.knowledge_crawl_scheduler import (
        stop_scheduler as stop_knowledge_crawl)
    stop_knowledge_crawl()
    # 城市门店月度考核
    from services.citystore_assessment_scheduler import (
        stop_scheduler as stop_citystore_assessment)
    stop_citystore_assessment()
    # 36号·AI智能推广调度器
    from services.promo_scheduler import stop_schedulers as stop_promo_schedulers
    stop_promo_schedulers()
    # 37号·AI智能网站同盟结算调度器
    from services.alliance_settle_scheduler import stop_scheduler as stop_alliance_settle
    stop_alliance_settle()
    # 40号·平台流量DV博主调度器
    from services.blogger_scheduler import stop_schedulers as stop_blogger_schedulers
    stop_blogger_schedulers()
    # 41号·AI智能代驾调度器
    from services.ride_scheduler import stop_schedulers as stop_ride_schedulers
    stop_ride_schedulers()
    # 43号·AI智能安全管理调度器
    from services.security_scheduler import stop_scheduler as stop_security_scheduler
    stop_security_scheduler()
    # 46号·AI治理与合规中枢调度器
    from services.ai_governance_scheduler import stop_scheduler as stop_ai_gov_scheduler
    stop_ai_gov_scheduler()
    # 50号·语音信值积分 T+1 结算调度器
    from services.xiaozhu_voice50_scheduler import (
        stop_scheduler as stop_voice50_settle)
    stop_voice50_settle()
    # 51号·小竹可信知识图谱巡检调度器
    from services.kg51_scheduler import (
        stop_scheduler as stop_kg51_inspect)
    stop_kg51_inspect()
    # 52号·小竹语音可用性评估告警调度器
    from services.us52_alert_scheduler import (
        stop_scheduler as stop_us52_alert)
    # 54号·小竹AI智能登录引擎学习调度器
    from services.login54_scheduler import (
        stop_scheduler as stop_login54_learn)
    stop_us52_alert()
    stop_login54_learn()
    # 55号·二维码AI智能管理学习调度器
    from services.qr55_scheduler import (
        stop_scheduler as stop_qr55_learn)
    stop_qr55_learn()
    # 56号·AI智能升级管理学习调度器
    from services.aiup56_scheduler import (
        stop_scheduler as stop_aiup56_learn)
    stop_aiup56_learn()
    # 57号·AI智能知识库学习调度器
    from services.kb57_scheduler import (
        stop_scheduler as stop_kb57_learn)
    stop_kb57_learn()
    # 58号·AI智能优化意图识别学习调度器
    from services.ii58_scheduler import (
        stop_scheduler as stop_ii58_learn)
    stop_ii58_learn()
    # 13号·老酒兑换: 新酒议价过期自动失效调度器
    from services.recycle_negotiation_scheduler import (
        stop_scheduler as stop_recycle_neg_expire)
    stop_recycle_neg_expire()
    # P1·会员管理: 等级到期考核调度器
    from services.member_level_scheduler import (
        stop_scheduler as stop_member_level_expire)
    stop_member_level_expire()
    # 超级会员智能库: 日度评估调度器
    from services.mtier_scheduler import (
        stop_scheduler as stop_mtier_evaluate)
    stop_mtier_evaluate()
    # 72号·AI智能自动引流: 健康度日度调度器
    from services.attract72_scheduler import (
        stop_scheduler as stop_attract72_health)
    stop_attract72_health()
    # 向量库三层架构·Agent 层定时体检
    from services.vectordb_agent_scheduler import (
        stop_scheduler as stop_vectordb_agent)
    stop_vectordb_agent()
    await close_redis_client()
    logger.info("清理完成")


# ============================================================
#  全局健康检查端点(不依赖任何业务模块, 供 Docker/K8s 探针使用)
# ============================================================

@app.get("/api/health", tags=["系统"])
async def health_check():
    """全局健康检查

    返回应用运行状态、运行时长和锁模式, 供容器编排系统探针使用。
    不依赖任何业务模块, 即使业务层异常也能响应。
    """
    return {
        "success": True,
        "status": "healthy",
        "uptime": uptime(),
        "lockMode": _get_lock_mode(),
    }


@app.get("/api/ready", tags=["系统"])
async def readiness_check():
    """就绪检查(readiness): 探测 DB / Redis 依赖

    与 /api/health(liveness) 刻意分离 —— liveness 不依赖任何业务
    模块, 否则业务层异常会让编排系统重启一个其实活着的进程
    (重启风暴)。本端点探依赖, 不可用返回 503, 编排系统据此
    摘流量而不重启。
    Redis 仅在 LOCK_MODE=redis 时纳入判定(本地/CI 零凭证全绿)。
    """
    from fastapi.responses import JSONResponse
    checks: dict = {}
    healthy = True

    # --- DB(MySQL): SELECT 1 往返; 探测异常记 unhealthy 但不抛 ---
    try:
        from sqlalchemy import text
        from db import get_session
        with get_session() as session:
            session.execute(text("SELECT 1"))
        checks["db"] = "ok"
    except Exception as exc:
        healthy = False
        checks["db"] = f"fail: {type(exc).__name__}"

    # --- Redis: 仅 redis 锁模式下才是硬依赖; 其余模式 skipped ---
    mode = _get_lock_mode()
    if mode == "redis":
        try:
            from core.locks import _get_redis_client
            client = await _get_redis_client()
            await client.ping()
            checks["redis"] = "ok"
        except Exception as exc:
            healthy = False
            checks["redis"] = f"fail: {type(exc).__name__}"
    else:
        checks["redis"] = f"skipped(lockMode={mode})"

    body = {
        "success": healthy,
        "status": "ready" if healthy else "not_ready",
        "uptime": uptime(),
        "lockMode": mode,
        "checks": checks,
    }
    return JSONResponse(
        status_code=200 if healthy else 503, content=body)


# ============================================================
#  P4.2 应用级指标: /metrics(Prometheus 文本格式) + HTTP 埋点中间件
# ============================================================

@app.get("/metrics", tags=["系统"])
async def metrics_endpoint(token: str = ""):
    """应用指标暴露(Prometheus 文本格式, 纯标准库采集)

    指标: HTTP(QPS/延迟/状态码) + LLM(调用成功率/延迟/回退)
    + RAG 缓存命中。供既有 Prometheus 栈(见 docker-compose.monitoring)
    抓取: job 配置 targets 指向本端点即可, 无需额外 exporter。

    P2 安全: 指标含全业务路径/QPS/错误率/LLM 调用量(侦察价值),
    生产建议设 METRICS_TOKEN 环境变量启用 token 防护(抓取侧拼
    ?token=xxx); 未设置时保持公开(本地开发零影响)。
    """
    expected = os.environ.get("METRICS_TOKEN", "")
    if expected and token != expected:
        raise HTTPException(status_code=403, detail="metrics token 无效")
    from core.metrics import metrics_text
    from fastapi.responses import PlainTextResponse
    return PlainTextResponse(metrics_text(), media_type="text/plain")


@app.middleware("http")
async def _http_metrics_middleware(request: Request, call_next):
    """HTTP 请求埋点: 计数(QPS/状态码) + 延迟直方图

    /metrics 自身不埋点(避免抓取行为污染业务指标)。
    """
    from core.metrics import (http_request_duration,
                              http_requests_total)
    path = request.url.path
    start = time.perf_counter()
    try:
        response = await call_next(request)
    except Exception:
        if path != "/metrics":
            http_requests_total.inc({"path": path, "code": 500})
            http_request_duration.observe(
                time.perf_counter() - start)
        raise
    if path != "/metrics":
        http_requests_total.inc(
            {"path": path, "code": response.status_code})
        http_request_duration.observe(time.perf_counter() - start)
    return response


# ============================================================
#  启动入口
# ============================================================

if __name__ == "__main__":
    import uvicorn

    _port = int(os.environ.get("PORT", "8000"))
    _host = os.environ.get("HOST", "0.0.0.0")
    _workers = int(os.environ.get("WORKERS", "1"))
    uvicorn.run(
        "main:app",
        host=_host,
        port=_port,
        workers=_workers,
        access_log=os.environ.get("ACCESS_LOG", "false").lower() == "true",
    )

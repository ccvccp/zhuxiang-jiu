# 插件化平台验收报告 2026-11-25T13:38:15

## L1 规范符合性(R1~R18 静态子集)
- 插件包: 6 个, 通过 6 个, 注册表工具 12 个
- 结论: PASS

  - PASS channel-distribution (digest 10183d48ec8e5226)
  - PASS ops-guard (digest 5dd78255eb55d733)
  - PASS product-catalog (digest eca57acfb98c537a)
  - PASS service-desk (digest 781a42ac84cdf2aa)
  - PASS store-builder (digest 9c2157f46ac69895)
  - PASS trade-order (digest 5835925dea3270ab)

## L2 MCP 协议面
- 端点: https://zyjiu.com/mcp(取证来源: ECS i-0jl2lh29xbe4d0sownat 本机取证 2026-11-25(带 Token 探测;Token 不落本文件/不回显))
- 带 Token initialize → 200
- 带 Token tools/list → 200 / 工具数 12
- 无 Token initialize → 403(期望 401/403)
- 结论: PASS

## L4 安全基线
- 密钥扫描命中: 无
- nginx 模板含 /mcp 反代: False
- 管理面 /api/mcp/status 无角色 → 401(期望 401/403)
- 结论: FAIL

## L5 发布门禁
- READY=2 BLOCKED=4
| 插件 | 已实现工具 | 规划工具 | 工具就绪 | 上线门禁 | 原因 |
| --- | --- | --- | --- | --- | --- |
| channel-distribution | - | distribute_product, settle_commission, trace_scan | 否 | BLOCKED | 无已实现工具(全部 planned) |
| ops-guard | - | health_probe, anomaly_alert, invoke_action | 否 | BLOCKED | 无已实现工具(全部 planned) |
| product-catalog | product.new, product.price, promo.query, wine.recommend, wine.craft, wine.verify, wine.reviews | ingest_material, batch_edit | 是 | READY | 工具就绪且 /mcp 公网可用 |
| service-desk | zs.search, xiaozhu.help, coupon.best_combo | chat.human, kb.write | 是 | READY | 工具就绪且 /mcp 公网可用 |
| store-builder | - | clarify_requirement, generate_theme, publish_draft | 否 | BLOCKED | 无已实现工具(全部 planned) |
| trade-order | - | order.query, order.remark, refund.apply | 否 | BLOCKED | 无已实现工具(全部 planned) |

## 结论
L1 PASS; L2 PASS; L4 FAIL; L5 READY=2 BLOCKED=4

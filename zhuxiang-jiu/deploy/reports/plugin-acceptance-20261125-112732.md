# 插件化平台验收报告 20261125-112732

## L1 规范符合性(R1~R18 静态子集)
- 插件包: 6 个, 通过 6 个, 注册表工具 12 个
  - PASS channel-distribution (digest 10183d48ec8e5226)
  - PASS ops-guard (digest 5dd78255eb55d733)
  - PASS product-catalog (digest eca57acfb98c537a)
  - PASS service-desk (digest 781a42ac84cdf2aa)
  - PASS store-builder (digest 9c2157f46ac69895)
  - PASS trade-order (digest 5835925dea3270ab)

## L2 MCP 协议面
- POST /mcp initialize → 404
- POST /mcp tools/list → 404
- GET /api/mcp/status → 401
- 结论: FAIL(生产未反代 /mcp)

## L4 安全基线
- 密钥扫描命中: 无
- nginx 含 /mcp 反代: False
- 管理面需 X-Role: True
- 结论: PASS

## L5 发布门禁
| 插件 | 已实现工具 | 规划工具 | 工具就绪 | 上线门禁 | 原因 |
| --- | --- | --- | --- | --- | --- |
| channel-distribution | - | distribute_product, settle_commission, trace_scan | 否 | BLOCKED | 无已实现工具(全部 planned) |
| ops-guard | - | health_probe, anomaly_alert, invoke_action | 否 | BLOCKED | 无已实现工具(全部 planned) |
| product-catalog | product.new, product.price, promo.query, wine.recommend, wine.craft, wine.verify, wine.reviews | ingest_material, batch_edit | 是 | BLOCKED | MCP 端点未上线(/mcp 404) |
| service-desk | zs.search, xiaozhu.help, coupon.best_combo | chat.human, kb.write | 是 | BLOCKED | MCP 端点未上线(/mcp 404) |
| store-builder | - | clarify_requirement, generate_theme, publish_draft | 否 | BLOCKED | 无已实现工具(全部 planned) |
| trade-order | - | order.query, order.remark, refund.apply | 否 | BLOCKED | 无已实现工具(全部 planned) |

## 结论
L1 PASS; L2 FAIL(生产未反代 /mcp); L4 PASS; L5 READY=0 BLOCKED=6

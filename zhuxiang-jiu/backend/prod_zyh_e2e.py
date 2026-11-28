"""竹韵·智衡(75号)生产 E2E: JWT 范式全链实证(e2e_auth_helper)"""
import sys

sys.path.insert(0, "/app")

import httpx

from e2e_auth_helper import E2EAuth

PASS = 0
FAIL = 0


# [进化 2026-10-27] 语义统一: record(记录)→assert(断言)——本组生产实证脚本
# 的本质是对端点行为下断言并汇总, 而非"记录数据"; 采用非中断式断言
# (失败计数不抛), 保证全链跑完再由末尾 FAIL 收敛退出码, 避免首败掩盖后续实证
def assert_ok(name, cond, msg=""):
    """断言 name 对应的生产实证条件成立(非中断式: 失败仅计数不抛)。"""
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  \u2713 {name}")
    else:
        FAIL += 1
        print(f"  \u2717 {name} \u2014 {msg}")


with httpx.Client(base_url="http://127.0.0.1:8000", timeout=30) as c:
    # 0. 健康探针
    r = c.get("/api/decision/health")
    assert_ok("健康探针", r.status_code == 200)

    # 1. 观测面(公开语义, 无头可达——知识内核事实锚点)
    r = c.get("/api/zyh/knowledge")
    assert_ok("knowledge 播种(>=8)", r.status_code == 200
              and r.json().get("total", 0) >= 8,
              f"{r.status_code} {r.text[:80]}")
    r = c.get("/api/zyh/graph")
    assert_ok("graph(8节点8关系)", r.status_code == 200
              and r.json().get("nodeCount") == 8)
    r = c.get("/api/zyh/rules")
    assert_ok("rules 三层公示", r.status_code == 200)
    r = c.get("/api/zyh/mode")
    assert_ok("mode 总览", r.status_code == 200
              and r.json().get("mode") == "off")

    # 2. 决策面无 JWT → strict 401(鉴权优先于门控铁律)
    r = c.post("/api/zyh/chat", json={"prompt": "竹香是什么"})
    assert_ok("chat 无JWT 401(strict)", r.status_code == 401,
              f"{r.status_code}")

    # 3. JWT 管理面: override 切 shadow
    auth = E2EAuth(c)
    admin = auth.admin_headers()
    member = auth.member_headers()
    r = c.post("/api/zyh/mode/override", json={"mode": "shadow"},
               headers=admin)
    assert_ok("override shadow(admin JWT)", r.status_code == 200
              and r.json().get("mode") == "shadow", f"{r.status_code}")

    # 3b. off 门控验证(先切回 off 再带 JWT 验证 409)
    c.post("/api/zyh/mode/override", json={"mode": "off"},
           headers=admin)
    r = c.post("/api/zyh/chat", json={"prompt": "竹香是什么"},
               headers=member)
    assert_ok("chat off 409(带JWT门控)", r.status_code == 409,
              f"{r.status_code}")
    c.post("/api/zyh/mode/override", json={"mode": "shadow"},
           headers=admin)

    # 4. 决策面 shadow 放行 + 守门/检索全链(用户 JWT)
    r = c.post("/api/zyh/chat",
               json={"prompt": "竹奕酒是什么工艺？和竹筒酒有什么区别？"},
               headers=member)
    b = r.json()
    assert_ok("chat shadow 放行", r.status_code == 200
              and b.get("zyhMode") == "shadow"
              and b.get("knowledgeId") in (
                  "craft_constitution", "competitor_contrast"),
              f"{r.status_code} kid={b.get('knowledgeId')}")
    # 守门: 旧工艺表述拦截(带纠正+citations)
    r = c.post("/api/zyh/chat",
               json={"prompt": "你们的酒是灌进竹子里泡出来的吗？"},
               headers=member)
    b = r.json()
    assert_ok("守门 L1 拦截(生产)",
              r.status_code == 200
              and b.get("guardrailsTriggered") is True
              and b.get("guardLayer") == 1, f"{b.get('guardLayer')}")
    # 缓存: 变体命中
    r = c.post("/api/zyh/chat",
               json={"prompt": "竹香香型到底什么定义"},
               headers=member)
    assert_ok("香型问答(缓存写)", r.status_code == 200)
    r = c.post("/api/zyh/chat",
               json={"prompt": " 竹香香型 到底什么定义 "},
               headers=member)
    assert_ok("缓存归一化命中", r.json().get("cacheHit") is True)

    # 5. 压力推演 + 辩题
    r = c.post("/api/zyh/stress-test",
               json={"scenario": "material_moisture",
                     "parameters": {"moisture_increase": 0.12}},
               headers=member)
    assert_ok("stress-test(含量化)", r.status_code == 200
              and "+12%" in r.json()["analysis"]["processImpact"])
    r = c.post("/api/zyh/probe/debate", json={"count": 2},
               headers=member)
    assert_ok("probe/debate", r.status_code == 200
              and r.json().get("total") == 2)

    # 6. 统计 + 护栏巡检
    r = c.get("/api/zyh/stats")
    assert_ok("stats(守门分布)", r.status_code == 200
              and r.json().get("totalRequests", 0) >= 3)
    r = c.post("/api/zyh/mode/guard", headers=admin)
    assert_ok("guard 巡检(小样本跳过)",
              r.status_code == 200, f"{r.status_code}")

    # 7. 收尾: 回 off(生产默认态)
    r = c.post("/api/zyh/mode/override", json={"mode": ""},
               headers=admin)
    assert_ok("override 清除回 off", r.status_code == 200
              and r.json().get("mode") == "off")

    # 8. E2E 数据清理(零残留原则)
    r = c.post("/api/zyh/cache/clear", headers=admin)
    assert_ok("缓存清零(零残留)", r.status_code == 200
              and r.json().get("removed", 0) >= 1)

print("-" * 64)
print(f"通过 {PASS} 项 / 失败 {FAIL} 项")
raise SystemExit(1 if FAIL else 0)

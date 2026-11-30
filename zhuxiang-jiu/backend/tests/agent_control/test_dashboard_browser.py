import json
from pathlib import Path
from urllib.parse import urlparse

import pytest
from playwright.sync_api import sync_playwright

pytestmark = pytest.mark.browser

ROOT = Path(__file__).resolve().parents[3]


@pytest.fixture
def dashboard_page(tmp_path):
    with sync_playwright() as playwright:
        executable = Path(playwright.chromium.executable_path)
        if not executable.is_file():
            pytest.skip(f"真实 Chromium 未安装：{executable}")
        browser = playwright.chromium.launch(headless=True)
        pages = []

        def open_page(*, width=390, height=844, role="operator", conflict=False,
                      tasks=None, runs=None, failure=None, refresh_failure=None):
            (ROOT / "agent-control-dashboard.html").read_text(encoding="utf-8")
            (ROOT / "css/agent-control-dashboard.css").read_text(encoding="utf-8")
            (ROOT / "js/agent-control-dashboard.js").read_text(encoding="utf-8")
            page = browser.new_page(viewport={"width": width, "height": height})
            pages.append(page)
            page.posts = []
            page.errors = []
            page.requests_seen = []
            page.on("pageerror", lambda error: page.errors.append(str(error)))
            topic = "<img src=x onerror=window.pwned=1>晨检任务"
            default_task = {
                "id": "t1", "runId": "run-1", "topic": topic, "status": "ready",
                "version": 7, "allowedActions": ["pause", "cancel"],
            }
            task_rows = [default_task] if tasks is None else tasks
            notification_rows = [
                {"deliveryId": "delivery-dead", "topic": "task.failed", "status": "dead", "version": 3},
                {"deliveryId": "delivery-reconciling", "topic": "task.failed", "status": "reconciling", "version": 4},
            ]
            run_rows = [{
                "runId": "run-1", "topic": "运行<iframe src=x>", "lifecycle": "acceptance",
                "version": 3, "issues": [1], "pullRequests": [],
                "currentDocument": {"revision": 3, "artifacts": []}, "blockers": [],
            }] if runs is None else runs

            def fulfill_json(route, data, status=200):
                route.fulfill(
                    status=status, content_type="application/json",
                    body=json.dumps({"success": status < 400, "data": data}, ensure_ascii=False),
                )

            def router(route):
                request = route.request
                parsed = urlparse(request.url)
                path = parsed.path
                if path == "/agent-control-dashboard.html":
                    route.fulfill(content_type="text/html", body=(
                        ROOT / "agent-control-dashboard.html").read_text(encoding="utf-8"))
                    return
                if path == "/css/agent-control-dashboard.css":
                    route.fulfill(content_type="text/css", body=(
                        ROOT / "css/agent-control-dashboard.css").read_text(encoding="utf-8"))
                    return
                if path == "/js/agent-control-dashboard.js":
                    route.fulfill(content_type="application/javascript", body=(
                        ROOT / "js/agent-control-dashboard.js").read_text(encoding="utf-8"))
                    return
                if path.startswith("/api/agent-control/"):
                    page.requests_seen.append((request.method, request.url))
                if failure and path == failure:
                    fulfill_json(route, "注入的加载失败", 500)
                    return
                if refresh_failure and path == refresh_failure and page.posts:
                    fulfill_json(route, "注入的刷新失败", 500)
                    return
                if path == "/api/agent-control/session":
                    fulfill_json(route, {
                        "roles": [role], "canOperate": role != "viewer",
                    })
                    return
                if path == "/api/agent-control/runs" and request.method == "GET":
                    fulfill_json(route, run_rows)
                    return
                if path == "/api/agent-control/tasks" and request.method == "GET":
                    fulfill_json(route, task_rows)
                    return
                if path.endswith("/attempts") and path.startswith("/api/agent-control/tasks/"):
                    task_id = path.rsplit("/", 2)[-2]
                    fulfill_json(route, [{
                        "id": "a-" + task_id, "taskId": task_id, "status": "failed",
                        "workerId": "worker-1", "error": "<svg onload=window.pwned=1>",
                        "artifacts": [], "revision": {"revision": 1},
                    }])
                    return
                if path == "/api/agent-control/cluster":
                    fulfill_json(route, {
                        "leader": {"ownerId": "scheduler-a"}, "backlog": {"ready": len(task_rows)},
                        "recovery": {"expiredAttempts": 0},
                    })
                    return
                if path == "/api/agent-control/notifications" and request.method == "GET":
                    fulfill_json(route, notification_rows)
                    return
                if path == "/api/agent-control/audit/export":
                    route.fulfill(
                        status=200, content_type="application/json",
                        headers={"Content-Disposition": 'attachment; filename="audit.json"'},
                        body=json.dumps({"success": True, "data": [], "meta": {"readOnly": True}}),
                    )
                    return
                if path.startswith("/api/agent-control/tasks/t1/") and request.method == "POST":
                    payload = request.post_data_json
                    page.posts.append((path, payload))
                    if conflict:
                        route.fulfill(
                            status=409, content_type="application/json",
                            body=json.dumps({"success": False, "detail": "task state version conflict"}),
                        )
                    else:
                        fulfill_json(route, {
                            "taskId": "t1", "status": "blocked",
                            "version": payload["expectedVersion"] + 1,
                        })
                    return
                if path.startswith("/api/agent-control/"):
                    fulfill_json(route, [])
                    return
                route.fulfill(status=404, content_type="text/plain", body="not found")

            page.route("**/*", router)
            page.goto("http://agent-control.test/agent-control-dashboard.html")
            assert page.evaluate("location.hostname") == "agent-control.test"
            page.evaluate("AgentControlDashboard.load()")
            if task_rows:
                page.wait_for_selector(f'[data-task-id="{task_rows[0]["id"]}"]')
            page.screenshot(path=str(tmp_path / f"dashboard-{width}-{role}.png"), full_page=True)
            return page

        yield open_page
        for page in pages:
            page.close()
        browser.close()


def test_dashboard_renders_untrusted_text_without_html_execution(dashboard_page):
    page = dashboard_page(role="viewer")
    assert "<img" in page.locator('article[data-task-id="t1"]').inner_text()
    assert page.evaluate("window.pwned || 0") == 0
    assert page.locator('article[data-task-id="t1"] img').count() == 0
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    assert page.errors == []


def test_all_operational_views_render_at_mobile_and_desktop(dashboard_page):
    for width in (390, 1440):
        page = dashboard_page(width=width)
        for view in ("runs", "tasks", "nodes", "schedules", "permissions",
                     "quotas", "notifications", "audit"):
            assert page.locator(f'[data-view="{view}"]').count() == 1
            assert page.locator(f'#view-{view}').count() == 1
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        assert page.errors == []


def test_zero_task_run_is_visible_and_operator_status_uses_session(dashboard_page):
    page = dashboard_page(tasks=[], runs=[{
        "runId": "empty", "topic": "零任务运行", "issues": [], "pullRequests": [],
        "currentDocument": {"revision": 2, "artifacts": []}, "blockers": [],
    }])
    assert "零任务运行" in page.locator("#runsList").inner_text()
    assert "可执行管理操作" in page.locator("#sessionState").inner_text()
    assert "只读" not in page.locator("#sessionState").inner_text()


def test_failed_view_is_visible_and_counted(dashboard_page):
    page = dashboard_page(failure="/api/agent-control/quotas")
    result = page.evaluate("AgentControlDashboard.load()")
    assert result["failedViews"] == 1
    assert "加载失败" in page.locator("#quotasList").inner_text()
    assert "1 个视图加载失败" in page.locator("#sessionState").inner_text()


def test_attempts_load_beyond_twenty_five_tasks(dashboard_page):
    tasks = [{
        "id": f"t{index}", "runId": "run-1", "topic": f"任务 {index}",
        "status": "ready", "version": 1, "allowedActions": [],
    } for index in range(27)]
    page = dashboard_page(tasks=tasks)
    attempt_requests = [url for method, url in page.requests_seen
                        if method == "GET" and "/attempts" in url]
    assert len(attempt_requests) == 27
    assert any("/tasks/t26/attempts" in url for url in attempt_requests)
    assert "a-t26" in page.locator("#attemptList").inner_text()


def assert_viewer_has_no_protected_controls(page):
    assert page.locator('[data-task-id="t1"] [data-action]').count() == 0
    assert page.locator('#notificationsList button').count() == 0
    protected = page.locator('[data-protected-control]')
    assert protected.count() >= 8
    assert protected.evaluate_all('nodes => nodes.every(node => node.hidden)')
    rejection = page.evaluate("""async () => {
      try {
        await AgentControlDashboard.perform('pause', 't1', 7, 'viewer 直接调用');
        return null;
      } catch (error) { return error.message; }
    }""")
    assert rejection and ('只读' in rejection or '权限' in rejection)
    assert page.posts == []


def test_read_only_principal_has_no_operation_buttons(dashboard_page):
    page = dashboard_page(role="viewer")
    assert_viewer_has_no_protected_controls(page)
    page.reload()
    assert page.evaluate("window.pwned || 0") == 0
    assert_viewer_has_no_protected_controls(page)
    page.evaluate("AgentControlDashboard.load()")
    assert_viewer_has_no_protected_controls(page)


def test_operator_session_restores_protected_controls_and_notification_retries(dashboard_page):
    page = dashboard_page(role="operator")
    protected = page.locator('[data-protected-control]')
    assert protected.count() >= 8
    assert protected.evaluate_all('nodes => nodes.every(node => !node.hidden)')
    assert page.locator('[data-task-id="t1"] [data-action]').count() == 2
    assert page.locator('#notificationsList button').count() == 2


def test_operator_conflict_is_reported_after_confirmation_and_sends_version(dashboard_page):
    page = dashboard_page(conflict=True)
    button = page.locator('[data-task-id="t1"] [data-action="pause"]')
    button.click()
    assert page.locator("#confirmDialog").evaluate("node => node.open")
    assert page.posts == []
    assert "7" in page.locator("#confirmImpact").inner_text()
    page.locator("#confirmReason").fill("晨检发现执行证据需要复核")
    page.locator("#confirmAction").click()
    page.locator("#sessionState", has_text="409").wait_for()
    assert len(page.posts) == 1
    path, payload = page.posts[0]
    assert path.endswith("/pause")
    assert payload["expectedVersion"] == 7
    assert len(payload["requestId"]) >= 8
    assert payload["reason"] == "晨检发现执行证据需要复核"
    assert page.errors == []


def test_dialog_supports_keyboard_confirmation_escape_and_focus(dashboard_page):
    page = dashboard_page()
    button = page.locator('[data-task-id="t1"] [data-action="pause"]')
    button.focus()
    page.keyboard.press("Enter")
    assert page.locator("#confirmDialog").evaluate("node => node.open")
    assert page.evaluate("document.activeElement.id") == "confirmReason"
    page.keyboard.press("Escape")
    assert not page.locator("#confirmDialog").evaluate("node => node.open")
    assert page.evaluate("document.activeElement.dataset.action") == "pause"
    assert page.posts == []

    page.keyboard.press("Enter")
    page.locator("#confirmReason").fill("键盘确认")
    page.locator("#confirmAction").focus()
    page.keyboard.press("Enter")
    page.locator("#sessionState", has_text="blocked").wait_for()
    assert len(page.posts) == 1
    assert page.errors == []


def test_successful_write_is_not_misreported_when_refresh_fails(dashboard_page):
    page = dashboard_page(refresh_failure="/api/agent-control/runs")
    page.locator('[data-action="pause"]').click()
    page.locator("#confirmReason").fill("确认暂停并检查证据")
    page.locator("#confirmAction").click()
    page.locator("#sessionState", has_text="操作完成").wait_for()
    assert "刷新失败" in page.locator("#sessionState").inner_text()
    assert "操作失败" not in page.locator("#sessionState").inner_text()
    assert not page.locator("#confirmDialog").evaluate("node => node.open")
    assert len(page.posts) == 1


def test_audit_filters_and_read_only_export_are_wired(dashboard_page):
    page = dashboard_page()
    page.locator('[data-view="audit"]').click()
    page.locator("#auditAction").fill("task.pause")
    page.locator("#auditRequestId").fill("request-browser")
    page.locator("#auditSearch").click()
    page.wait_for_timeout(100)
    assert any("action=task.pause" in url and "requestId=request-browser" in url
               for method, url in page.requests_seen if "/audit?" in url)
    page.locator("#auditExport").click()
    page.locator("#sessionState", has_text="导出").wait_for()
    assert any("/audit/export?" in url and "action=task.pause" in url
               for method, url in page.requests_seen)
    assert page.errors == []


def test_touch_targets_and_focus_indicators_are_accessible(dashboard_page):
    page = dashboard_page()
    button = page.locator('[data-task-id="t1"] [data-action="pause"]')
    box = button.bounding_box()
    assert box["height"] >= 44 and box["width"] >= 44
    button.focus()
    outline = button.evaluate("node => getComputedStyle(node).outlineStyle")
    assert outline != "none"
    page.emulate_media(reduced_motion="reduce")
    assert page.evaluate("matchMedia('(prefers-reduced-motion: reduce)').matches")

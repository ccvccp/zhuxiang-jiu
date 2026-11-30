'use strict';

const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const test = require('node:test');
const vm = require('node:vm');

const root = path.resolve(__dirname, '..');
const script = fs.readFileSync(path.join(root, 'js/agent-control-dashboard.js'), 'utf8');
const html = fs.readFileSync(path.join(root, 'agent-control-dashboard.html'), 'utf8');

class FakeElement {
  constructor(tagName, id = '') {
    this.tagName = tagName.toUpperCase();
    this.id = id;
    this.children = [];
    this.dataset = {};
    this.attributes = {};
    this.listeners = {};
    this.value = '';
    this.open = false;
    this.disabled = false;
    this._text = '';
    this.className = '';
    this.classList = { add: (...names) => { this.className += ` ${names.join(' ')}`; } };
  }
  set textContent(value) { this._text = String(value); this.children = []; }
  get textContent() { return this._text; }
  append(...nodes) { this.children.push(...nodes); }
  replaceChildren(...nodes) { this.children = nodes; }
  setAttribute(name, value) { this.attributes[name] = String(value); }
  addEventListener(name, listener) { this.listeners[name] = listener; }
  showModal() { this.open = true; }
  close() { this.open = false; if (this.listeners.close) this.listeners.close(); }
  focus() {}
  click() { if (this.listeners.click) this.listeners.click({ target: this }); }
}

function response(data, status = 200) {
  return {
    ok: status < 400,
    status,
    async json() {
      return status < 400 ? { success: true, data } : { success: false, detail: data };
    },
  };
}

function dashboardHarness(options = {}) {
  const elements = new Map();
  for (const match of html.matchAll(/id="([^"]+)"/g)) {
    elements.set(match[1], new FakeElement('div', match[1]));
  }
  const document = {
    createElement: (tag) => new FakeElement(tag),
    getElementById(id) {
      if (!elements.has(id)) elements.set(id, new FakeElement('div', id));
      return elements.get(id);
    },
    querySelectorAll() { return []; },
  };
  const calls = [];
  let activeAttemptRequests = 0;
  let maxActiveAttemptRequests = 0;
  const storage = new Map([['adminSessionToken', 'verified-node-session']]);
  const tasks = options.tasks || [{ id: 'node-task', runId: 'run-node', topic: '<img src=x onerror=1>',
    status: 'ready', version: 4, allowedActions: ['pause'] }];
  const sandbox = {
    console,
    document,
    location: { hostname: 'agent-control.test' },
    sessionStorage: {
      getItem: (key) => storage.get(key) || null,
      setItem: (key, value) => storage.set(key, value),
    },
    crypto: { randomUUID: () => 'node-request-00000001' },
    fetch: async (url, fetchOptions = {}) => {
      calls.push({ url, options: fetchOptions });
      const pathname = url.split('?')[0];
      if (pathname === '/api/agent-control/session') {
        return response(options.session || { roles: ['operator'], canOperate: true });
      }
      if (pathname === '/api/agent-control/tasks' && (!fetchOptions.method || fetchOptions.method === 'GET')) {
        return response(tasks);
      }
      if (pathname === '/api/agent-control/runs') return response(options.runs || []);
      if (pathname === '/api/agent-control/notifications' && (!fetchOptions.method || fetchOptions.method === 'GET')) {
        return response(options.notifications || []);
      }
      if (options.failure && pathname === options.failure) return response('加载测试失败', 500);
      if (pathname === '/api/agent-control/deployments/summary') {
        return response(options.summary || {
          scope: 'deployment:staging@aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa',
          planHash: 'a'.repeat(64), confirmation: 'DEPLOY TEST', humanReadable: '完整摘要',
          redactedPlan: { credential: '[REDACTED]' },
        });
      }
      if (pathname === '/api/agent-control/deployments/approve') {
        return response({ approvalId: 'approval-node-1', status: 'approved' });
      }
      if (pathname === '/api/agent-control/deployments/execute') {
        return response({ executionRequestId: 'execution-node-1', status: 'pending', dryRun: true, production: false });
      }
      if (pathname.startsWith('/api/agent-control/tasks/') && pathname.endsWith('/attempts')) {
        activeAttemptRequests += 1;
        maxActiveAttemptRequests = Math.max(maxActiveAttemptRequests, activeAttemptRequests);
        await new Promise((resolve) => setTimeout(resolve, options.attemptDelay || 0));
        activeAttemptRequests -= 1;
        return response([]);
      }
      if (!fetchOptions.method || fetchOptions.method === 'GET') return response([]);
      return response({ taskId: 'node-task', status: 'blocked', version: 5 });
    },
  };
  sandbox.window = sandbox;
  vm.createContext(sandbox);
  vm.runInContext(script, sandbox, { filename: 'agent-control-dashboard.js' });
  return { sandbox, elements, calls, maxActiveAttempts: () => maxActiveAttemptRequests };
}

test('load exposes the explicit API and renders untrusted task text as text', async () => {
  const { sandbox, elements } = dashboardHarness();
  assert.equal(typeof sandbox.AgentControlDashboard.load, 'function');
  assert.equal(typeof sandbox.AgentControlDashboard.perform, 'function');
  await sandbox.AgentControlDashboard.load();
  const card = elements.get('taskList').children[0];
  assert.equal(card.dataset.taskId, 'node-task');
  assert.equal(card.children[0].textContent, '<img src=x onerror=1>');
  assert.equal(card.children[0].children.length, 0);
});

test('protected writes default to deny before session load and for viewer sessions', async () => {
  const { sandbox, elements, calls } = dashboardHarness({
    session: { roles: ['viewer'], canOperate: false },
    notifications: [{ deliveryId: 'dead-node', topic: 'task.failed', status: 'dead', version: 2 }],
  });
  await assert.rejects(
    () => sandbox.AgentControlDashboard.perform('pause', 'node-task', 4, '未验证会话'), /只读|权限/,
  );
  await sandbox.AgentControlDashboard.load();
  await assert.rejects(
    () => sandbox.AgentControlDashboard.perform('pause', 'node-task', 4, 'viewer 写入'), /只读|权限/,
  );
  assert.equal(calls.filter((item) => item.options.method === 'POST').length, 0);
  assert.equal(elements.get('taskList').children[0].children.some((child) => child.tagName === 'BUTTON'), false);
  assert.equal(elements.get('notificationsList').children[0].children.some(
    (child) => child.tagName === 'BUTTON',
  ), false);
});

test('perform requires and trims an explicit caller reason', async () => {
  const { sandbox, calls } = dashboardHarness();
  await sandbox.AgentControlDashboard.load();
  await assert.rejects(() => sandbox.AgentControlDashboard.perform('pause', 'node-task', 4), /理由/);
  await assert.rejects(() => sandbox.AgentControlDashboard.perform('pause', 'node-task', 4, '   '), /理由/);
  assert.equal(calls.filter((item) => item.options.method === 'POST').length, 0);
  await sandbox.AgentControlDashboard.perform('pause', 'node-task', 4, '  调用者明确理由  ');
  const call = calls.find((item) => item.options.method === 'POST');
  assert.equal(call.url, '/api/agent-control/tasks/node-task/pause');
  assert.equal(call.options.headers['X-Admin-Token'], 'verified-node-session');
  const payload = JSON.parse(call.options.body);
  assert.equal(payload.expectedVersion, 4);
  assert.equal(payload.requestId, 'node-request-00000001');
  assert.equal(payload.reason, '调用者明确理由');
});

test('load exposes zero-task runs and uses session permissions rather than task count', async () => {
  const emptyRun = { runId: 'empty-run', topic: 'zero task run', issues: [] };
  const { sandbox, elements } = dashboardHarness({
    tasks: [], runs: [emptyRun], session: { roles: ['operator'], canOperate: true },
  });
  const result = await sandbox.AgentControlDashboard.load();
  assert.equal(elements.get('runsList').children[0].children[0].textContent, 'zero task run');
  assert.match(elements.get('sessionState').textContent, /可执行管理操作/);
  assert.doesNotMatch(elements.get('sessionState').textContent, /只读/);
  assert.equal(result.tasks, 0);
});

test('load makes failed views visible and counts them exactly', async () => {
  const { sandbox, elements } = dashboardHarness({ failure: '/api/agent-control/quotas' });
  const result = await sandbox.AgentControlDashboard.load();
  assert.equal(result.failedViews, 1);
  assert.match(elements.get('quotasList').children[0].textContent, /加载失败/);
  assert.match(elements.get('sessionState').textContent, /1 个视图加载失败/);
});

test('load requests attempts for every task beyond the old 25 task cutoff', async () => {
  const tasks = Array.from({ length: 27 }, (_, index) => ({
    id: `task-${index}`, runId: 'run-node', topic: `task ${index}`,
    status: 'ready', version: 1, allowedActions: [],
  }));
  const { sandbox, calls } = dashboardHarness({ tasks });
  await sandbox.AgentControlDashboard.load();
  const attemptCalls = calls.filter((item) => /\/tasks\/task-\d+\/attempts$/.test(item.url));
  assert.equal(attemptCalls.length, 27);
  assert.ok(attemptCalls.some((item) => item.url.includes('task-26')));
});

test('dashboard source avoids HTML injection sinks and includes every operational view', () => {
  for (const sink of ['innerHTML', 'outerHTML', 'insertAdjacentHTML', 'document.write']) {
    assert.equal(script.includes(sink), false, `forbidden dynamic HTML sink: ${sink}`);
  }
  assert.ok(script.includes('textContent'));
  for (const view of ['runs', 'tasks', 'nodes', 'schedules', 'permissions',
    'quotas', 'notifications', 'audit']) {
    assert.ok(html.includes(`data-view="${view}"`));
    assert.ok(html.includes(`id="view-${view}"`));
  }
  assert.ok(html.includes('<dialog id="confirmDialog"'));
  assert.ok(html.includes('http-equiv="Content-Security-Policy"'));
  assert.ok(html.includes('id="auditAction"'));
  assert.ok(html.includes('id="auditExport"'));
});


test('load bounds attempt request concurrency without dropping tasks', async () => {
  const tasks = Array.from({ length: 27 }, (_, index) => ({
    id: `bounded-${index}`, runId: 'run-node', topic: `bounded ${index}`,
    status: 'ready', version: 1, allowedActions: [],
  }));
  const harness = dashboardHarness({ tasks, attemptDelay: 5 });
  await harness.sandbox.AgentControlDashboard.load();
  const attemptCalls = harness.calls.filter((item) => /\/tasks\/bounded-\d+\/attempts$/.test(item.url));
  assert.equal(attemptCalls.length, 27);
  assert.ok(harness.maxActiveAttempts() > 1, 'requests should still make concurrent progress');
  assert.ok(harness.maxActiveAttempts() <= 6,
    `peak concurrency ${harness.maxActiveAttempts()} exceeds the bounded worker pool`);
});


test('protected policy operation sends MFA, version, request id and parsed config', async () => {
  const { sandbox, elements, calls } = dashboardHarness();
  await sandbox.AgentControlDashboard.load();
  elements.get('policyExpectedVersion').value = '3';
  elements.get('policyReason').value = '  更新隔离仓库策略  ';
  elements.get('policyReauthToken').value = 'fresh-policy-mfa';
  elements.get('policyKey').value = 'auto-merge:example/repository';
  elements.get('policyRepositoryId').value = '42';
  elements.get('policyConfig').value = '{"allowed_base":"main","required_checks":[]}';
  elements.get('policyEnabled').checked = false;
  await sandbox.AgentControlDashboard.operations.editPolicy();
  const call = calls.find((item) => item.url === '/api/agent-control/policies');
  assert.ok(call);
  const payload = JSON.parse(call.options.body);
  assert.deepEqual(payload, {
    expectedVersion: 3, requestId: 'node-request-00000001',
    reauthToken: 'fresh-policy-mfa', reason: '更新隔离仓库策略',
    policyKey: 'auto-merge:example/repository', repositoryId: 42,
    config: { allowed_base: 'main', required_checks: [] }, enabled: false,
  });
});

test('notifications retry only a real delivery id and retain visible refresh errors', async () => {
  const notifications = [
    { eventId: 'event-only', topic: 'task.pause', status: 'pending' },
    { eventId: 'event-dead', deliveryId: 'delivery-dead', topic: 'task.failed', status: 'dead', version: 7 },
  ];
  const { sandbox, elements, calls } = dashboardHarness({ notifications });
  await sandbox.AgentControlDashboard.load();
  const list = elements.get('notificationsList');
  assert.equal(list.children[0].children.some((child) => child.tagName === 'BUTTON'), false);
  assert.equal(list.children[1].children.some((child) => child.tagName === 'BUTTON'), true);
  elements.get('notificationRetryReason').value = '重新投递已终止通知';
  elements.get('notificationReauthToken').value = 'fresh-notify-mfa';
  await sandbox.AgentControlDashboard.operations.retryNotification('delivery-dead', 7);
  const call = calls.find((item) => item.url.endsWith('/notifications/delivery-dead/retry'));
  assert.ok(call);
  const payload = JSON.parse(call.options.body);
  assert.equal(payload.expectedVersion, 7);
  assert.equal(payload.reauthToken, 'fresh-notify-mfa');
  assert.equal(payload.requestId, 'node-request-00000001');
});

test('deployment controls bind summary approval and dry-run request without production', async () => {
  const { sandbox, elements, calls } = dashboardHarness();
  await sandbox.AgentControlDashboard.load();
  const plan = {
    runId: 'run-node', environment: 'staging', mergeCommit: 'a'.repeat(40),
    expectedRevision: 4,
    steps: [{ step_id: 'validate.release', driver: 'noop', arguments: {}, reversible: true }],
    healthChecks: [{ step_id: 'validate.health', driver: 'noop', arguments: {}, reversible: true }],
    rollbackSteps: [], irreversibleSteps: [],
  };
  elements.get('deploymentPlan').value = JSON.stringify(plan);
  elements.get('deploymentReauthToken').value = 'fresh-summary-mfa';
  await sandbox.AgentControlDashboard.operations.summarizeDeployment();
  let call = calls.find((item) => item.url.endsWith('/deployments/summary'));
  assert.equal(JSON.parse(call.options.body).reauthToken, 'fresh-summary-mfa');
  elements.get('deploymentConfirmation').value = 'DEPLOY TEST';
  elements.get('deploymentApprovalReason').value = '人工核对完整摘要';
  await sandbox.AgentControlDashboard.operations.approveDeployment();
  call = calls.find((item) => item.url.endsWith('/deployments/approve'));
  let payload = JSON.parse(call.options.body);
  assert.equal(payload.expectedVersion, 4);
  assert.equal(payload.confirmation, 'DEPLOY TEST');
  elements.get('deploymentExecuteReauthToken').value = 'fresh-execute-mfa';
  elements.get('deploymentExecuteReason').value = '仅验证 dry-run 驱动';
  await sandbox.AgentControlDashboard.operations.requestDeploymentExecution();
  call = calls.find((item) => item.url.endsWith('/deployments/execute'));
  payload = JSON.parse(call.options.body);
  assert.equal(payload.approvalId, 'approval-node-1');
  assert.equal(payload.planHash, 'a'.repeat(64));
  assert.equal(payload.dryRun, true);
  assert.equal(payload.production, false);
});

test('protected operation failures remain visible and no unsafe HTML sink is introduced', async () => {
  const { sandbox, elements, calls } = dashboardHarness({ failure: '/api/agent-control/policies' });
  await sandbox.AgentControlDashboard.load();
  elements.get('policyExpectedVersion').value = '1';
  elements.get('policyReason').value = '验证失败可见';
  elements.get('policyReauthToken').value = 'fresh-policy-mfa';
  elements.get('policyKey').value = 'auto-merge:example/repository';
  elements.get('policyRepositoryId').value = '1';
  elements.get('policyConfig').value = '{}';
  await assert.rejects(() => sandbox.AgentControlDashboard.operations.editPolicy(), /HTTP 500/);
  assert.match(elements.get('operationStatus').textContent, /操作失败/);
  assert.ok(calls.some((item) => item.url === '/api/agent-control/policies'));
  for (const sink of ['innerHTML', 'outerHTML', 'insertAdjacentHTML', 'document.write']) {
    assert.equal(script.includes(sink), false);
  }
});

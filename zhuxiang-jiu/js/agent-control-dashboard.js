(function () {
  'use strict';

  var actionLabels = { pause: '暂停', resume: '恢复', cancel: '取消', retry: '重试' };
  var pendingOperation = null;
  var lastTrigger = null;
  var viewSources = [
    { path: '/api/agent-control/nodes', target: 'nodesList', primary: 'workerId' },
    { path: '/api/agent-control/cluster', target: 'clusterList', primary: 'leader' },
    { path: '/api/agent-control/schedules', target: 'schedulesList', primary: 'scheduleKey' },
    { path: '/api/agent-control/grants', target: 'grantsList', primary: 'role' },
    { path: '/api/agent-control/quotas', target: 'quotasList', primary: 'scopeKey' },
    { path: '/api/agent-control/audit', target: 'auditList', primary: 'action' }
  ];
  var deploymentState = { plan: null, summary: null, approval: null };
  var operationSession = { canOperate: false };

  function assertCanOperate() {
    if (operationSession.canOperate !== true) {
      throw new Error('当前会话为只读视图，没有执行管理操作的权限');
    }
  }

  function applyOperationPermissions(session) {
    operationSession = { canOperate: session && session.canOperate === true };
    document.querySelectorAll('[data-protected-control]').forEach(function (control) {
      control.hidden = !operationSession.canOperate;
    });
    if (!operationSession.canOperate) {
      pendingOperation = null;
      var dialog = document.getElementById('confirmDialog');
      if (dialog.open) dialog.close();
    }
  }

  async function request(path, options) {
    var token = sessionStorage.getItem('adminSessionToken') || '';
    var response = await fetch(path, Object.assign({}, options || {}, {
      headers: Object.assign({
        'Content-Type': 'application/json',
        'X-Admin-Token': token
      }, options && options.headers ? options.headers : {})
    }));
    var body = await response.json();
    if (!response.ok || !body.success) {
      var detail = body.detail || body.error || '请求失败';
      throw new Error(detail + ' (HTTP ' + response.status + ')');
    }
    return body.data;
  }

  function textElement(tag, className, value) {
    var node = document.createElement(tag);
    if (className) node.className = className;
    node.textContent = value;
    return node;
  }

  function displayValue(value) {
    if (value === null || value === undefined || value === '') return '—';
    if (typeof value === 'object') return JSON.stringify(value);
    return String(value);
  }

  function emptyNode(message) {
    return textElement('p', 'empty-state', message || '当前范围暂无记录');
  }

  function openConfirmation(action, taskId, version, trigger) {
    assertCanOperate();
    pendingOperation = { action: action, taskId: taskId, version: version };
    lastTrigger = trigger;
    var impact = document.getElementById('confirmImpact');
    impact.textContent = '操作：' + actionLabels[action] + '；任务：' + taskId +
      '；期望版本：' + version + '。暂停或取消会撤销活动 worker 的写入资格，历史证据保留。';
    var reason = document.getElementById('confirmReason');
    reason.value = '';
    document.getElementById('confirmDialog').showModal();
    reason.focus();
  }

  function taskNode(task) {
    var article = document.createElement('article');
    article.className = 'task-card';
    article.dataset.taskId = task.id;
    var title = textElement('h3', '', task.topic || task.id);
    var state = textElement('p', '', '状态：' + task.status);
    var meta = textElement('p', 'task-meta',
      '运行：' + (task.runId || '—') + ' · 类型：' + (task.taskType || '—') +
      ' · 版本：' + displayValue(task.version));
    var attempt = textElement('p', 'task-meta',
      '当前 attempt：' + displayValue(task.currentAttemptId) +
      ' · 重试次数：' + displayValue(task.retryCount));
    article.append(title, state, meta, attempt);

    var actions = operationSession.canOperate === true && Array.isArray(task.allowedActions) ?
      task.allowedActions : [];
    if (actions.length) {
      var toolbar = document.createElement('div');
      toolbar.className = 'task-actions';
      actions.forEach(function (action) {
        if (!Object.prototype.hasOwnProperty.call(actionLabels, action)) return;
        var button = document.createElement('button');
        button.type = 'button';
        button.dataset.action = action;
        button.dataset.taskId = task.id;
        button.dataset.expectedVersion = String(task.version);
        button.textContent = actionLabels[action];
        button.addEventListener('click', function () {
          openConfirmation(action, task.id, task.version, button);
        });
        toolbar.append(button);
      });
      article.append(toolbar);
    }
    return article;
  }

  function renderTasks(tasks) {
    var list = document.getElementById('taskList');
    var rows = Array.isArray(tasks) ? tasks : [];
    if (!rows.length) {
      list.replaceChildren(emptyNode());
      return;
    }
    list.replaceChildren.apply(list, rows.map(taskNode));
  }

  function recordNode(record, primary) {
    var article = document.createElement('article');
    article.className = 'record-card';
    var keys = Object.keys(record || {});
    var primaryValue = record && record[primary];
    article.append(textElement('h3', '', displayValue(primaryValue || (record && record.id) || '记录')));
    var details = document.createElement('dl');
    keys.forEach(function (key) {
      if (key === primary || key === 'chainHash' || key === 'beforeHash' || key === 'afterHash') return;
      var term = document.createElement('dt');
      term.textContent = key;
      var value = document.createElement('dd');
      value.textContent = displayValue(record[key]);
      details.append(term, value);
    });
    article.append(details);
    return article;
  }

  function renderRecords(targetId, records, primary) {
    var list = document.getElementById(targetId);
    var rows = Array.isArray(records) ? records : (records && typeof records === 'object' ? [records] : []);
    if (!rows.length) {
      list.replaceChildren(emptyNode());
      return;
    }
    list.replaceChildren.apply(list, rows.map(function (record) {
      return recordNode(record, primary);
    }));
  }

  function renderFailure(targetId, error) {
    var list = document.getElementById(targetId);
    list.replaceChildren(emptyNode('加载失败：' + error.message));
  }

  function requiredValue(id) {
    var value = document.getElementById(id).value.trim();
    if (!value) throw new Error(id + ' 不能为空');
    return value;
  }

  function integerValue(id, minimum) {
    var value = Number(requiredValue(id));
    if (!Number.isSafeInteger(value) || value < minimum) {
      throw new Error(id + ' 必须是大于等于 ' + minimum + ' 的整数');
    }
    return value;
  }

  function freshReauth(id) {
    var token = requiredValue(id);
    if (token.length < 8) throw new Error('fresh MFA token 至少需要 8 个字符');
    return token;
  }

  function requestId() {
    return crypto.randomUUID ? crypto.randomUUID() :
      'control-' + Date.now() + '-' + Math.random().toString(16).slice(2);
  }

  function protectedPayload(expectedVersion, reason, reauthToken) {
    assertCanOperate();
    if (!Number.isSafeInteger(expectedVersion) || expectedVersion < 1) {
      throw new Error('expectedVersion 必须是正整数');
    }
    if (typeof reason !== 'string' || !reason.trim()) throw new Error('必须填写操作原因');
    if (typeof reauthToken !== 'string' || reauthToken.length < 8) {
      throw new Error('必须提供 fresh MFA token');
    }
    return {
      expectedVersion: expectedVersion,
      requestId: requestId(),
      reauthToken: reauthToken,
      reason: reason.trim()
    };
  }

  function operationStatus(message) {
    document.getElementById('operationStatus').textContent = message;
  }

  async function submitProtected(path, payload, resultTarget) {
    assertCanOperate();
    operationStatus('正在提交受保护操作；请勿重复点击');
    try {
      var result = await request(path, { method: 'POST', body: JSON.stringify(payload) });
      if (resultTarget) renderRecords(resultTarget, result, 'id');
      operationStatus('操作已完成：' + (result.status || result.version || result.id || '已登记'));
      return result;
    } catch (error) {
      operationStatus('操作失败：' + error.message);
      throw error;
    }
  }

  async function editPolicy() {
    var payload = protectedPayload(
      integerValue('policyExpectedVersion', 1), requiredValue('policyReason'),
      freshReauth('policyReauthToken')
    );
    payload.policyKey = requiredValue('policyKey');
    payload.repositoryId = integerValue('policyRepositoryId', 1);
    payload.config = JSON.parse(requiredValue('policyConfig'));
    payload.enabled = Boolean(document.getElementById('policyEnabled').checked);
    return submitProtected('/api/agent-control/policies', payload, 'policyEditorResult');
  }

  async function adjustQuota() {
    var payload = protectedPayload(
      integerValue('quotaExpectedVersion', 1), requiredValue('quotaReason'),
      freshReauth('quotaReauthToken')
    );
    [
      ['quotaMaxConcurrency', 'maxConcurrency'],
      ['quotaMaxModelCalls', 'maxModelCalls'],
      ['quotaMaxTokens', 'maxTokens'],
      ['quotaMaxRuntimeSeconds', 'maxRuntimeSeconds'],
      ['quotaMaxGithubCalls', 'maxGithubCalls']
    ].forEach(function (field) {
      var raw = document.getElementById(field[0]).value.trim();
      if (raw !== '') {
        var value = Number(raw);
        if (!Number.isSafeInteger(value) || value < 0) throw new Error(field[0] + ' 必须是非负整数');
        payload[field[1]] = value;
      }
    });
    return submitProtected(
      '/api/agent-control/quotas/' + encodeURIComponent(requiredValue('quotaId')), payload
    );
  }

  async function changeEmergencyStop() {
    var payload = protectedPayload(
      integerValue('emergencyExpectedVersion', 1), requiredValue('emergencyReason'),
      freshReauth('emergencyReauthToken')
    );
    payload.operation = requiredValue('emergencyOperation');
    payload.scopeType = requiredValue('emergencyScopeType');
    payload.scopeKey = document.getElementById('emergencyScopeKey').value.trim();
    var repository = document.getElementById('emergencyRepositoryId').value.trim();
    if (repository) payload.repositoryId = integerValue('emergencyRepositoryId', 1);
    return submitProtected('/api/agent-control/emergency-stops', payload);
  }

  async function retryNotification(deliveryId, version) {
    var payload = protectedPayload(
      version, requiredValue('notificationRetryReason'), freshReauth('notificationReauthToken')
    );
    return submitProtected(
      '/api/agent-control/notifications/' + encodeURIComponent(deliveryId) + '/retry', payload
    );
  }

  function notificationNode(record) {
    var article = recordNode(record, 'topic');
    if (operationSession.canOperate === true && record.deliveryId &&
        Number.isInteger(record.version) && ['dead', 'reconciling'].includes(record.status)) {
      var button = textElement('button', 'secondary-button', '重试此 delivery');
      button.type = 'button';
      button.addEventListener('click', async function () {
        button.disabled = true;
        try {
          await retryNotification(record.deliveryId, record.version);
          try {
            await loadNotifications();
            operationStatus('通知重试已登记，列表已刷新');
          } catch (refreshError) {
            operationStatus('通知重试已登记，但刷新失败：' + refreshError.message);
          }
        } catch (error) {
          operationStatus('通知重试失败：' + error.message);
        } finally {
          button.disabled = false;
        }
      });
      article.append(button);
    }
    return article;
  }

  function renderNotifications(records) {
    var rows = Array.isArray(records) ? records : [];
    var list = document.getElementById('notificationsList');
    if (!rows.length) {
      list.replaceChildren(emptyNode());
      return;
    }
    list.replaceChildren.apply(list, rows.map(notificationNode));
  }

  async function loadNotifications() {
    try {
      renderNotifications(await request('/api/agent-control/notifications'));
    } catch (error) {
      renderFailure('notificationsList', error);
      throw error;
    }
  }

  function deploymentPlan() {
    var plan = JSON.parse(requiredValue('deploymentPlan'));
    if (!plan || typeof plan !== 'object' || Array.isArray(plan)) {
      throw new Error('部署计划必须是 JSON 对象');
    }
    return plan;
  }

  async function summarizeDeployment() {
    assertCanOperate();
    var plan = deploymentPlan();
    var reauthToken = freshReauth('deploymentReauthToken');
    operationStatus('正在验证 fresh MFA 并生成完整脱敏摘要');
    try {
      var summary = await request('/api/agent-control/deployments/summary', {
        method: 'POST', body: JSON.stringify({ plan: plan, reauthToken: reauthToken })
      });
      deploymentState = { plan: plan, summary: summary, approval: null };
      renderRecords('deploymentSummaryResult', summary, 'scope');
      document.getElementById('deploymentConfirmation').value = '';
      document.getElementById('deploymentApprovalResult').replaceChildren();
      document.getElementById('deploymentExecuteResult').replaceChildren();
      operationStatus('MFA 已验证；请核对完整摘要与确认字符串');
      return summary;
    } catch (error) {
      deploymentState = { plan: null, summary: null, approval: null };
      operationStatus('部署摘要失败：' + error.message);
      throw error;
    }
  }

  async function approveDeployment() {
    if (!deploymentState.plan || !deploymentState.summary) {
      throw new Error('必须先验证 MFA 并生成部署摘要');
    }
    var confirmation = requiredValue('deploymentConfirmation');
    if (confirmation !== deploymentState.summary.confirmation) {
      throw new Error('确认字符串与当前部署摘要不一致');
    }
    var payload = protectedPayload(
      deploymentState.plan.expectedRevision, requiredValue('deploymentApprovalReason'),
      freshReauth('deploymentReauthToken')
    );
    payload.plan = deploymentState.plan;
    payload.confirmation = confirmation;
    var approval = await submitProtected('/api/agent-control/deployments/approve', payload);
    deploymentState.approval = approval;
    document.getElementById('deploymentApprovalId').value = approval.approvalId;
    renderRecords('deploymentApprovalResult', approval, 'approvalId');
    return approval;
  }

  async function requestDeploymentExecution() {
    if (!deploymentState.plan || !deploymentState.summary) {
      throw new Error('部署 dry-run 请求必须绑定当前完整摘要');
    }
    var payload = protectedPayload(
      deploymentState.plan.expectedRevision, requiredValue('deploymentExecuteReason'),
      freshReauth('deploymentExecuteReauthToken')
    );
    payload.approvalId = requiredValue('deploymentApprovalId');
    payload.planHash = deploymentState.summary.planHash;
    payload.dryRun = true;
    payload.production = false;
    return submitProtected(
      '/api/agent-control/deployments/execute', payload, 'deploymentExecuteResult'
    );
  }

  function bindOperation(id, handler) {
    document.getElementById(id).addEventListener('click', async function () {
      try {
        await handler();
      } catch (error) {
        operationStatus('操作失败：' + error.message);
      }
    });
  }

  async function loadRecords(path, targetId, primary) {
    try {
      var records = await request(path);
      renderRecords(targetId, records, primary);
    } catch (error) {
      renderFailure(targetId, error);
      throw error;
    }
  }

  async function loadAttempts(tasks) {
    var results = new Array(tasks.length);
    var nextIndex = 0;
    async function worker() {
      while (nextIndex < tasks.length) {
        var index = nextIndex;
        nextIndex += 1;
        try {
          var value = await request(
            '/api/agent-control/tasks/' + encodeURIComponent(tasks[index].id) + '/attempts'
          );
          results[index] = { status: 'fulfilled', value: value };
        } catch (error) {
          results[index] = { status: 'rejected', reason: error };
        }
      }
    }
    var workers = [];
    var concurrency = Math.min(6, tasks.length);
    for (var index = 0; index < concurrency; index += 1) workers.push(worker());
    await Promise.all(workers);
    var attempts = [];
    var failed = false;
    results.forEach(function (result) {
      if (result.status === 'fulfilled' && Array.isArray(result.value)) {
        attempts.push.apply(attempts, result.value);
      } else if (result.status === 'rejected') {
        failed = true;
      }
    });
    if (failed) {
      var error = new Error('部分或全部 attempt 请求失败');
      renderFailure('attemptList', error);
      throw error;
    }
    renderRecords('attemptList', attempts, 'id');
  }

  async function load() {
    var state = document.getElementById('sessionState');
    state.textContent = '正在验证管理员会话并同步控制面数据';
    var core = await Promise.all([
      request('/api/agent-control/session'),
      request('/api/agent-control/tasks')
    ]);
    var session = core[0] || {};
    var tasks = Array.isArray(core[1]) ? core[1] : [];
    applyOperationPermissions(session);
    renderTasks(tasks);

    var work = [
      loadRecords('/api/agent-control/runs', 'runsList', 'topic'),
      loadAttempts(tasks),
      loadNotifications()
    ];
    viewSources.forEach(function (source) {
      work.push(loadRecords(source.path, source.target, source.primary));
    });
    var results = await Promise.allSettled(work);
    var failed = results.filter(function (result) { return result.status === 'rejected'; }).length;
    state.textContent = '已同步 ' + tasks.length + ' 项任务 · ' +
      (operationSession.canOperate ? '当前会话可执行管理操作' : '当前会话为只读视图') +
      (failed ? ' · ' + failed + ' 个视图加载失败' : '');
    return { tasks: tasks.length, failedViews: failed };
  }

  async function perform(action, taskId, expectedVersion, reason) {
    assertCanOperate();
    if (!Object.prototype.hasOwnProperty.call(actionLabels, action)) {
      throw new Error('不支持的管理操作');
    }
    if (!Number.isInteger(expectedVersion) || expectedVersion < 1) {
      throw new Error('expectedVersion 必须是正整数');
    }
    if (typeof reason !== 'string' || !reason.trim()) {
      throw new Error('必须提供非空白的操作理由');
    }
    var requestId = crypto.randomUUID ? crypto.randomUUID() :
      'control-' + Date.now() + '-' + Math.random().toString(16).slice(2);
    var payload = {
      expectedVersion: expectedVersion,
      requestId: requestId,
      reason: reason.trim()
    };
    var reauthToken = sessionStorage.getItem('adminReauthToken') || '';
    if (reauthToken) payload.reauthToken = reauthToken;
    return request('/api/agent-control/tasks/' + encodeURIComponent(taskId) + '/' + action, {
      method: 'POST',
      body: JSON.stringify(payload)
    });
  }

  function auditQuery(endpoint) {
    var parameters = new URLSearchParams();
    [
      ['action', 'auditAction'],
      ['requestId', 'auditRequestId'],
      ['result', 'auditResult'],
      ['from', 'auditFrom'],
      ['to', 'auditTo']
    ].forEach(function (field) {
      var value = document.getElementById(field[1]).value.trim();
      if (value) parameters.set(field[0], value);
    });
    var query = parameters.toString();
    return '/api/agent-control/' + endpoint + (query ? '?' + query : '');
  }

  async function searchAudit() {
    var state = document.getElementById('sessionState');
    try {
      var records = await request(auditQuery('audit'));
      renderRecords('auditList', records, 'action');
      state.textContent = '审计筛选完成 · 只读查询';
    } catch (error) {
      renderFailure('auditList', error);
      state.textContent = '审计加载失败：' + error.message;
    }
  }

  async function exportAudit() {
    var state = document.getElementById('sessionState');
    try {
      var response = await fetch(auditQuery('audit/export'), {
        headers: {
          'Accept': 'application/json',
          'X-Admin-Token': sessionStorage.getItem('adminSessionToken') || ''
        }
      });
      var body = await response.json();
      if (!response.ok || !body.success) {
        throw new Error((body.detail || body.error || '导出失败') + ' (HTTP ' + response.status + ')');
      }
      var blob = new Blob([JSON.stringify(body.data, null, 2)], { type: 'application/json' });
      var url = URL.createObjectURL(blob);
      var link = document.createElement('a');
      link.href = url;
      link.download = 'agent-control-audit.json';
      document.body.append(link);
      link.click();
      link.remove();
      URL.revokeObjectURL(url);
      state.textContent = '审计导出完成 · 只读文件';
    } catch (error) {
      state.textContent = '审计导出失败：' + error.message;
    }
  }

  function selectView(button) {
    var view = button.dataset.view;
    if (view === 'operations' && operationSession.canOperate !== true) return;
    document.querySelectorAll('[data-view]').forEach(function (item) {
      item.setAttribute('aria-selected', item === button ? 'true' : 'false');
    });
    document.querySelectorAll('[data-view-panel]').forEach(function (panel) {
      panel.hidden = panel.dataset.viewPanel !== view;
    });
  }

  document.querySelectorAll('[data-view]').forEach(function (button) {
    button.addEventListener('click', function () { selectView(button); });
  });
  document.getElementById('refreshButton').addEventListener('click', function () {
    load().catch(function (error) {
      document.getElementById('sessionState').textContent = error.message;
    });
  });
  document.getElementById('auditSearch').addEventListener('click', searchAudit);
  document.getElementById('auditExport').addEventListener('click', exportAudit);
  document.getElementById('cancelAction').addEventListener('click', function () {
    document.getElementById('confirmDialog').close();
  });
  document.getElementById('confirmDialog').addEventListener('close', function () {
    pendingOperation = null;
    if (lastTrigger && typeof lastTrigger.focus === 'function') lastTrigger.focus();
  });
  document.getElementById('confirmAction').addEventListener('click', async function () {
    if (!pendingOperation) return;
    var operation = pendingOperation;
    var reason = document.getElementById('confirmReason');
    if (!reason.value.trim()) {
      document.getElementById('sessionState').textContent = '请填写操作原因';
      reason.focus();
      return;
    }
    var confirm = document.getElementById('confirmAction');
    confirm.disabled = true;
    try {
      var result;
      try {
        result = await perform(operation.action, operation.taskId, operation.version, reason.value);
      } catch (error) {
        document.getElementById('sessionState').textContent = error.message;
        return;
      }
      document.getElementById('confirmDialog').close();
      reason.value = '';
      var completed = '操作完成：' + result.status + ' · 新版本 ' + result.version;
      try {
        var refreshed = await load();
        document.getElementById('sessionState').textContent = completed +
          (refreshed.failedViews ? ' · 刷新失败：' + refreshed.failedViews + ' 个视图加载失败' : '');
      } catch (error) {
        document.getElementById('sessionState').textContent = completed + ' · 刷新失败：' + error.message;
      }
    } finally {
      confirm.disabled = false;
    }
  });

  bindOperation('policySubmit', editPolicy);
  bindOperation('quotaSubmit', adjustQuota);
  bindOperation('emergencySubmit', changeEmergencyStop);
  bindOperation('deploymentSummarySubmit', summarizeDeployment);
  bindOperation('deploymentApproveSubmit', approveDeployment);
  bindOperation('deploymentExecuteSubmit', requestDeploymentExecution);

  window.AgentControlDashboard = {
    load: load,
    perform: perform,
    request: request,
    operations: {
      editPolicy: editPolicy,
      adjustQuota: adjustQuota,
      changeEmergencyStop: changeEmergencyStop,
      retryNotification: retryNotification,
      summarizeDeployment: summarizeDeployment,
      approveDeployment: approveDeployment,
      requestDeploymentExecution: requestDeploymentExecution
    }
  };
  if (!location.hostname.endsWith('.test')) {
    load().catch(function (error) {
      document.getElementById('sessionState').textContent = error.message;
    });
  }
}());

import * as db from './outbox.js';
import {downloadText} from './migration.js';
import {voice} from './voice.js';

const el = id => document.getElementById(id);
const node = (tag, content) => Object.assign(document.createElement(tag), {textContent: content});
const button = (label, fn) => Object.assign(node('button', label), {type: 'button', onclick: fn});
const pathFor = id => 'tasks/' + encodeURIComponent(id);
const reasons = {
  AGENT_AUTH_REQUIRED: '请管理员在主机上登录智能体。',
  AGENT_UNAVAILABLE: '请管理员检查主机上的智能体安装与配置。',
  AGENT_PROTOCOL_ERROR: '智能体未返回有效结果。',
  ISOLATION_UNAVAILABLE: '请管理员检查主机的隔离配置。',
  WORKSPACE_UNAVAILABLE: '主机无法准备工作区。',
  PROJECT_DISABLED: '项目已停用。',
  CAPACITY_UNAVAILABLE: '主机当前容量不足。',
  CHECK_FAILED: '验证未通过。',
  OUTPUT_UNAVAILABLE: '没有可交付的结果。',
  TIME_LIMIT: '已达到时间限制。',
  ROUND_LIMIT: '已达到执行轮数限制。',
  RUN_INTERRUPTED: '运行已中断。',
  TERMINATION_UNCONFIRMED: '主机仍在核实工作进程是否停止。',
};
const errors = {
  AUTH_REQUIRED: '连接已过期，请重新连接。',
  CSRF_INVALID: '会话验证已更新，请重新连接。',
  INVALID_REQUEST: '内容无效，请检查文字和项目。',
  FORBIDDEN: '此设备当前没有操作权限。',
  NOT_FOUND: '此设备无法访问该记录。',
  IDEMPOTENCY_CONFLICT: '这条消息和主机记录冲突。',
  STATE_CONFLICT: '任务状态已变化。',
  DECISION_STALE: '问题已关闭。',
  PROJECT_DISABLED: '项目已停用。',
  PAIR_INVALID: '配对已过期或无效，请使用新的邀请码。',
  PAIR_APPROVAL_PENDING: '仍在等待管理员批准。',
};
const finalStates = new Set(['succeeded', 'failed', 'canceled']);
const channel = typeof BroadcastChannel === 'function' ? new BroadcastChannel('agentset-phone') : null;
const emptyQueue = () => ({pending: [], received: [], closedDecisions: []});

class PhoneError extends Error {}

let active, session, health, projects = [], connected = false, candidate, pairing;
let context = null, draftId = null, draftTimer, draftSave = Promise.resolve(), submitting = false;
let timeline = [], questions = [], stoppable = [], latestTask = null, queue = emptyQueue(), echoes = new Map();
let loadedProject = null, nextCursor = null, historyPages = 1, loadedPages = 0, projectVersion = 0;
let viewSignature = null, jumpToLatest = false, booting = true;
let refreshing = false, refreshAgain = false, flushing = false, lease = null, retryAt = 0, failures = 0;
let pollAt = 0, version = 0, queueRead = 0;

function message(id, value) {
  if (el(id).textContent !== value) el(id).textContent = value;
}

function showError(value = '') {
  const id = unlocked() ? 'error' : 'pairError';
  message(id, value);
  el(id).hidden = !value;
}
const errorText = error => error instanceof PhoneError ? error.message : '暂时无法完成，请重试。';
const scope = () => active?.scope;
const unlocked = () => Boolean(active && !active.locked && Date.parse(active.expiresAt) > Date.now() && !candidate);
const notify = () => channel?.postMessage('changed');

async function api(path, body, auth = session) {
  const headers = body === undefined ? {} : {'Content-Type': 'application/json'};
  if (body !== undefined && auth?.csrfToken) headers['X-CSRF-Token'] = auth.csrfToken;
  const response = await fetch('/v1/' + path, {
    method: body === undefined ? 'GET' : 'POST', headers, cache: 'no-store',
    credentials: 'same-origin', redirect: 'error', signal: AbortSignal.timeout(8000),
    body: body === undefined ? undefined : JSON.stringify(body),
  }).catch(() => { throw Object.assign(new PhoneError('无法连接主机，请稍后重试。'), {transport: true}); });
  if (response.status === 204) return null;
  const data = await response.json().catch(() => null);
  if (!response.ok || !data) {
    const code = data?.error?.code;
    const error = new PhoneError(errors[code] || '主机暂时无法完成。');
    const delay = response.headers.get('Retry-After');
    const seconds = Number(delay);
    throw Object.assign(error, {
      status: response.ok ? 0 : response.status,
      code,
      retryAfter: Number.isFinite(seconds) ? seconds * 1000 : Math.max(0, Date.parse(delay) - Date.now()) || 0,
    });
  }
  return data;
}

function projectFor(id) { return projects.find(item => item.id === id); }

const selectedProject = () => el('project').value;
const projectKey = () => 'agentset-project:' + scope();

function rememberProject() {
  try { localStorage.setItem(projectKey(), selectedProject()); } catch { /* The open page still has the choice. */ }
}

function renderProjects(preferred) {
  const select = el('project');
  if (!preferred) {
    try { preferred = localStorage.getItem(projectKey()); } catch { /* Use the first project. */ }
  }
  select.replaceChildren(...projects.map(project =>
    Object.assign(node('option', project.name), {value: project.id})));
  if (projectFor(preferred)) select.value = preferred;
  select.hidden = projects.length <= 1;
}

function answerContext(question) {
  const {taskId, data} = question;
  return {action: 'messages', kind: 'answer', decisionId: data.decisionId, taskId,
    projectId: selectedProject(), allowed: true};
}

function alreadyAnswered({taskId, decisionId}) {
  return queue.pending.some(item => !item.problem && item.target === taskId &&
    item.body.kind === 'answer' && item.body.decisionId === decisionId) ||
    queue.received.some(item => item.target === taskId && item.decisionId === decisionId) ||
    timeline.some(item => item.type === 'decision_answered' && item.taskId === taskId &&
      item.data.decisionId === decisionId);
}

function decisionClosed({taskId, decisionId}) {
  return queue.closedDecisions.some(item => item.taskId === taskId && item.decisionId === decisionId);
}

const canAnswer = target => !decisionClosed(target) && !alreadyAnswered(target);

function openQuestions() {
  return questions.filter(item => canAnswer(answerContext(item)));
}

function replyTarget() {
  if (context) return context;
  const question = openQuestions()[0];
  if (question) return answerContext(question);
  if (!latestTask) return null;
  const base = {taskId: latestTask.id, projectId: selectedProject(), allowed: true};
  if (latestTask.state === 'running' && latestTask.canControl) {
    return {...base, action: 'messages', kind: 'guidance'};
  }
  if (finalStates.has(latestTask.state)) return {...base, action: 'create'};
  return null;
}

function sendBlock(target) {
  if (target?.allowed !== undefined && target.allowed !== true) return '';
  const project = projectFor(target?.projectId || selectedProject());
  if (!project) return '暂无可用项目。';
  if (target?.action === 'messages') {
    return project.permissions.includes('control_own') || project.permissions.includes('control_shared')
      ? '' : '这个项目无法发消息。';
  }
  if (!project.enabled) return '项目已停用。';
  if (!project.permissions.includes('create')) return '这个项目无法发消息。';
  if (!connected || !navigator.onLine || !health) return '';
  if (!health.canAccept) return '主机暂时无法收消息。';
  return '';
}

function canCompose(target = replyTarget()) {
  return unlocked() && (!target || target.allowed === true) && !sendBlock(target) &&
    (target?.kind !== 'answer' || canAnswer(target)) &&
    (!connected || !navigator.onLine || loadedProject === selectedProject());
}

const speech = voice({
  editable: () => unlocked() && !submitting, connected: () => connected && navigator.onLine,
  save: onDraftInput, redraw: controls, error: showError,
});

function controls() {
  const ready = unlocked();
  el('work').hidden = !ready;
  el('pair').hidden = ready || booting;
  el('pairForm').hidden = Boolean(pairing?.pending || candidate || active?.locked === 'local');
  el('unlock').hidden = active?.locked !== 'local' || active?.logoutPending;
  el('finishLogout').hidden = !active?.logoutPending;
  el('switchDevice').hidden = !candidate;
  message('pairTitle', active?.locked === 'local' ? '手机已锁定' : '连接手机');
  message('connection', candidate ? '请确认切换到新设备。'
    : active?.logoutPending ? '联网后可退出主机。'
      : active?.locked === 'local' || pairing?.pending ? ''
        : active ? '输入新邀请码，重新连接此设备。' : '输入主机管理员给的邀请码。');
  el('connection').hidden = !el('connection').textContent;

  const target = replyTarget();
  const blocked = ready ? sendBlock(target) : '';
  const canSend = canCompose(target) && !submitting && !speech.recording();
  message('blocked', blocked);
  el('blocked').hidden = !blocked;
  el('send').disabled = !canSend || !el('draft').value.trim();
  el('project').disabled = Boolean(context) || submitting || speech.recording();
  const closed = context?.kind === 'answer' && decisionClosed(context);
  const answered = context?.kind === 'answer' && !closed && alreadyAnswered(context);
  const unavailable = closed || answered || context?.allowed === false;
  el('replyUnavailable').hidden = !unavailable && context?.allowed !== null;
  el('discardTarget').hidden = !unavailable;
  message('replyStatus', answered ? '这个问题已有答复。'
    : !unavailable && context?.allowed === null ? '联网后验证回复。' : '原问题或任务已关闭。');
  el('draft').placeholder = target?.kind === 'answer' ? '输入回答' : '发消息';
  for (const choice of el('thread').querySelectorAll('.choices button')) {
    choice.disabled = submitting || speech.recording() || (connected && loadedProject !== selectedProject());
  }
  if (!ready && el('options').open) el('options').close();
  if (!ready && el('taskInfo').open) el('taskInfo').close();
  speech.update();
  if (submitting) el('draft').readOnly = true;
}

function readDraftId() {
  try { return sessionStorage.getItem('agentset-draft'); } catch { return null; }
}
function rememberDraftId(id) {
  try { sessionStorage.setItem('agentset-draft', id); } catch { /* The IndexedDB record is still available. */ }
}

// Only references are saved with a draft. Restored targets are checked with the host.
function replyReference(value) {
  if (!value) return null;
  const {taskId, projectId, action, kind, decisionId, editedFailure} = value;
  return {taskId, projectId, action, kind, decisionId, editedFailure};
}

function draftRecord() {
  return {scope: scope(), id: draftId, text: el('draft').value, projectId: selectedProject(),
    context: replyReference(context), savedAt: new Date().toISOString()};
}

function onDraftInput() {
  if (!el('draft').value.trim() && !context?.editedFailure) context = null;
  else if (!context) context = replyTarget();
  controls();
  scheduleDraft();
}

function scheduleDraft() {
  clearTimeout(draftTimer);
  draftTimer = setTimeout(() => void saveDraft(), 250);
}

function saveDraft() {
  clearTimeout(draftTimer);
  if (!unlocked() || submitting || !draftId) return draftSave;
  const draft = draftRecord();
  draftSave = draftSave.then(() => db.saveDraft(draft))
    .catch(() => { if (scope() === draft.scope && unlocked()) showError('无法保存草稿。'); });
  return draftSave;
}

async function openScope() {
  const current = scope();
  const existing = readDraftId();
  const draft = existing ? await db.draftAt(current, existing) : null;
  if (scope() !== current || !unlocked()) return;
  draftId = existing || crypto.randomUUID();
  rememberDraftId(draftId);
  renderProjects();
  if (draft) restoreDraft(draft);
  await renderQueue();
}

function restoreDraft(draft) {
  el('draft').value = draft.text || '';
  const reference = replyReference(draft.context);
  context = reference && {...reference, allowed: null};
  const project = context?.projectId || draft.projectId;
  if (projectFor(project) && selectedProject() !== project) {
    el('project').value = project;
    resetConversation();
  }
  controls();
}

async function menu() {
  const current = version;
  const drafts = (await db.draftsFor(scope())).filter(draft => draft.text.trim() && draft.id !== draftId);
  if (current !== version || !unlocked()) return;
  if (!el('options').open) el('options').showModal();
  renderTaskActions();
  renderQueueMenu();
  el('queueMenu').open = false;
  el('networkScope').open = false;
  el('restoreDrafts').hidden = !drafts.length;
  el('draftChoices').hidden = true;
  el('draftChoices').replaceChildren(...drafts.sort((a, b) => b.savedAt.localeCompare(a.savedAt)).map(draft =>
    button(draft.text.trim().slice(0, 65), async () => {
      if (scope() !== draft.scope || !unlocked() || submitting || speech.recording()) return;
      const text = el('draft').value;
      if (text.trim() && text !== draft.text && !confirm('替换当前草稿？')) return;
      await saveDraft();
      if (current !== version || !unlocked()) return;
      draftId = draft.id;
      rememberDraftId(draftId);
      restoreDraft(draft);
      el('options').close();
      el('draft').focus();
      void refresh();
    })));
}

function resetConversation() {
  projectVersion++;
  timeline = [];
  questions = [];
  stoppable = [];
  latestTask = null;
  loadedProject = null;
  nextCursor = null;
  historyPages = 1;
  loadedPages = 0;
  el('older').disabled = false;
  jumpToLatest = true;
  renderThread();
  renderTaskActions();
}

function clearView() {
  version++;
  clearTimeout(draftTimer);
  speech.reset();
  el('draft').value = '';
  context = null;
  projects = [];
  health = null;
  if (lease) void db.release(lease.scope, lease.token).catch(() => {});
  queue = emptyQueue();
  echoes.clear();
  renderProjects();
  el('draftChoices').replaceChildren();
  el('outbox').replaceChildren();
  delete el('outbox').dataset.items;
  el('taskDetails').replaceChildren();
  for (const id of ['pairError', 'error']) {
    message(id, '');
    el(id).hidden = true;
  }
  resetConversation();
  controls();
}


async function lock(kind, logoutPending = false, expected = scope(), clearPending = false) {
  // Lock the local view before the asynchronous store update and notify the other tabs on commit.
  session = null;
  connected = false;
  candidate = null;
  if (active?.scope === expected && active) {
    active = {...active, locked: kind, logoutPending};
    clearView();
  }
  const previous = await db.identity();
  if (previous?.scope !== expected) {
    await readLocal();
    return false;
  }
  if (previous) {
    const next = {...previous, locked: kind, logoutPending};
    if (!await db.setIdentity(next, previous.revision, clearPending)) {
      await readLocal();
      return false;
    }
    notify();
    active = await db.identity();
  } else {
    clearView();
  }
  controls();
  return Boolean(active?.scope === expected && active?.locked);
}

async function adopt(auth, allowChange = false, allowUnlock = false) {
  const current = await db.identity();
  const nextScope = db.scopeFor(auth);
  if (current?.scope && current.scope !== nextScope && !allowChange) {
    if (!current.locked && await db.setIdentity({...current, locked: 'identity'}, current.revision)) notify();
    candidate = auth;
    active = await db.identity();
    session = null;
    connected = false;
    clearView();
    return false;
  }
  if (current?.locked === 'local' && !allowUnlock) {
    active = current;
    session = null;
    connected = false;
    clearView();
    return false;
  }
  const fresh = await api('projects', undefined, auth);
  const confirmed = await api('session');
  if (db.scopeFor(confirmed) !== nextScope) throw new PhoneError('设备身份已变化，请重新验证。');
  const {csrfToken, ...publicData} = confirmed;
  const next = {...publicData, scope: nextScope, projects: fresh.items, locked: null, logoutPending: false};
  const changed = current?.scope !== nextScope || current?.locked || !draftId || el('work').hidden;
  if (!await db.setIdentity(next, current?.revision)) return false;
  active = await db.identity();
  if (active?.scope !== nextScope || active.locked) return false;
  candidate = null;
  session = {...publicData, csrfToken};
  connected = true;
  projects = fresh.items;
  if (changed) {
    retryAt = 0;
    failures = 0;
    clearView();
    projects = fresh.items;
    await openScope();
  } else {
    renderProjects(selectedProject());
  }
  return true;
}

async function verifyDelivery(expected) {
  const verified = await api('session');
  const current = await db.identity();
  if (db.scopeFor(verified) !== expected || current?.scope !== expected || current.locked) {
    if (current?.scope === expected && !current.locked) await adopt(verified);
    throw new PhoneError('设备身份已变化或本机已锁定。');
  }
  session = verified;
  return verified;
}

async function refresh() {
  if (document.hidden || !navigator.onLine) return;
  if (refreshing) {
    refreshAgain = true;
    return;
  }
  refreshing = true;
  let current = version;
  try {
    if (!unlocked() || !connected || !session) {
      if (!await adopt(await api('session'))) return;
    } else {
      await verifyDelivery(scope());
    }
    current = version;
    const [snapshot, choices] = await Promise.all([api('health'), api('projects')]);
    if (current !== version) return;
    health = snapshot;
    if (JSON.stringify(choices.items) !== JSON.stringify(projects)) {
      const previous = selectedProject();
      projects = choices.items;
      renderProjects(previous);
      if (previous !== selectedProject()) resetConversation();
      const known = await db.identity();
      if (current === version && known?.scope === scope() && !known.locked) {
        await db.setIdentity({...known, projects}, known.revision);
      }
    }
    if (current !== version) return;
    controls();
    await loadConversation();
    if (current !== version) return;
    await recheckReply();
    if (current === version) controls();
  } catch (error) {
    if (current === version) await handle(error);
  } finally {
    booting = false;
    controls();
    refreshing = false;
    pollAt = Date.now() + (connected ? Math.max(5000, 650 * (historyPages + 3)) : 12000);
    if (refreshAgain) {
      refreshAgain = false;
      void refresh();
    }
    void flush();
  }
}

async function handle(error, background = true) {
  if (error.status === 401) {
    if (!active && !pairing) return;
    if (active?.locked !== 'auth') await lock('auth');
  }
  if (error.transport) connected = false;
  controls();
  if (!background || !unlocked() && error.status !== 401) {
    showError(errorText(error));
  }
}

function operation(action, body, target, label, projectId = selectedProject()) {
  return {scope: scope(), requestId: body.requestId, action, body, target, label, projectId,
    createdAt: new Date().toISOString()};
}

function validText(text) {
  return text.trim() && (!text.isWellFormed || text.isWellFormed()) &&
    new TextEncoder().encode(text).length <= 16 * 1024;
}

function composeOperation(text, target) {
  const requestId = crypto.randomUUID();
  const projectId = target?.projectId || selectedProject();
  if (target?.action === 'messages') {
    const body = {requestId, text, kind: target.kind};
    if (target.decisionId) body.decisionId = target.decisionId;
    return operation('messages', body, target.taskId, target.kind === 'answer' ? '回答' : '补充消息', projectId);
  }
  const body = {requestId, projectId, text};
  if (target?.taskId) body.parentTaskId = target.taskId;
  return operation('create', body, null, '消息', projectId);
}

async function enqueue(item, draft = null) {
  const saved = await db.enqueue(item, draft);
  if (!saved) throw new PhoneError('手机已锁定，请先解锁。');
  if (saved === 'alreadyAnswered' || saved === 'decisionClosed') {
    await renderQueue();
    throw new PhoneError(saved === 'decisionClosed' ? errors.DECISION_STALE : '这个问题已有答复。');
  }
  notify();
}

async function send(choice, reference) {
  const question = reference && openQuestions().find(item =>
    item.taskId === reference.taskId && item.data.decisionId === reference.data.decisionId);
  if (reference && !question) return;
  const target = question ? answerContext(question) : replyTarget();
  const text = question ? choice : el('draft').value;
  if (submitting || !canCompose(target) || speech.recording()) return;
  if (!validText(text)) { showError('消息太长或无法发送。'); return; }
  const keepDraft = question && Boolean(el('draft').value.trim());
  if (keepDraft && !context && replyTarget()?.decisionId === target.decisionId) context = target;
  submitting = true;
  controls();
  const item = composeOperation(text, target);
  const draft = !question || keepDraft ? draftRecord() : null;
  const current = version;
  if (draft) clearTimeout(draftTimer);
  try {
    await draftSave;
    if (current !== version) return;
    if (keepDraft && !await db.saveDraft(draft)) throw new PhoneError('草稿未能保存，请重试。');
    if (current !== version) return;
    await enqueue(item, question ? null : draft);
    if (current === version && unlocked()) {
      if (!question) {
        el('draft').value = '';
        context = null;
      }
      showError();
      jumpToLatest = true;
      await renderQueue();
    }
  } catch (error) {
    if (current === version) showError(error.name === 'QuotaExceededError'
      ? '存储空间不足，消息未发。'
      : error instanceof PhoneError ? error.message : '消息未发，请再试。');
  } finally {
    submitting = false;
    controls();
    void flush();
  }
}

async function taskControl(action, id) {
  if (queue.pending.some(item => !item.problem && item.action === action && item.target === id)) return;
  const cancel = action === 'cancel';
  if (cancel && !confirm('停止处理这条消息？')) return;
  for (const modal of ['options', 'taskInfo']) if (el(modal).open) el(modal).close();
  await enqueue(operation(action, {requestId: crypto.randomUUID()}, id, cancel ? '停止任务' : '重试任务'));
  await renderQueue();
  void flush();
}


function validReceipt(receipt, item) {
  return receipt.requestId === item.requestId && typeof receipt.taskId === 'string' && receipt.taskId &&
    (!item.target || item.target === receipt.taskId) && typeof receipt.state === 'string' &&
    Number.isSafeInteger(receipt.eventSeq) && receipt.eventSeq >= 1 &&
    (item.action !== 'create' || (receipt.state === 'queued' && Number.isFinite(Date.parse(receipt.createdAt)))) &&
    (item.action !== 'messages' || (typeof receipt.messageId === 'string' && receipt.messageId));
}

async function deliver(item, auth) {
  const path = item.action === 'create' ? 'tasks' : pathFor(item.target) + '/' + item.action;
  try {
    return await api(path, item.body, auth);
  } catch (error) {
    if (error.code !== 'CSRF_INVALID') throw error;
    return api(path, item.body, await verifyDelivery(item.scope));
  }
}

function delayDelivery(error) {
  failures++;
  const jitter = Math.random() * 500;
  retryAt = Date.now() + Math.max(error.retryAfter || 0, Math.min(30000, 1000 * 2 ** Math.min(5, failures)) + jitter);
}

async function flush() {
  if (flushing || !unlocked() || !connected || !navigator.onLine || document.hidden || Date.now() < retryAt) return;
  flushing = true;
  const expected = scope();
  const token = crypto.randomUUID();
  let heartbeat;
  let delivered = false;
  try {
    const {pending} = await db.queueFor(expected);
    if (!pending.some(item => !item.problem) || !await db.acquire(expected, token)) return;
    lease = {scope: expected, token};
    heartbeat = setInterval(() => void db.renew(expected, token).catch(() => {}), 4000);
    const auth = await verifyDelivery(expected);
    for (const next of pending) {
      if (document.hidden || !unlocked() || scope() !== expected) return;
      const item = await db.claim(expected, token, next.requestId);
      if (!item) continue;
      if (!next.attempted) {
        notify();
        void renderQueue().catch(() => {});
      }
      try {
        const receipt = await deliver(item, auth);
        if (!validReceipt(receipt, item)) throw new PhoneError('主机未返回有效回执，将用原操作编号重试。');
        if (!await db.settle(expected, token, item.requestId, {receipt})) return;
        if (item.body.text && scope() === expected) echoes.set(item.requestId, {...item, receipt});
        failures = 0;
        delivered = true;
        notify();
      } catch (error) {
        if (error.status >= 400 && error.status < 500 &&
            ![401, 408, 429].includes(error.status) && error.code !== 'CSRF_INVALID') {
          if (!await db.settle(expected, token, item.requestId, {problem: error.message, problemCode: error.code})) return;
          notify();
        } else {
          throw error;
        }
      }
    }
  } catch (error) {
    delayDelivery(error);
    if (scope() === expected) {
      if (error.code === 'BASELINE_UNAVAILABLE') showError('主机暂时无法打开项目。');
      if (error.status === 503 && error.code !== 'BASELINE_UNAVAILABLE') void refresh();
      await handle(error, true);
    }
  } finally {
    clearInterval(heartbeat);
    if (lease?.token === token) {
      lease = null;
      await db.release(expected, token).catch(() => {});
    }
    flushing = false;
    await renderQueue().catch(() => {});
    if (delivered && scope() === expected && connected && !document.hidden) void refresh();
  }
}

const eventKey = item => item.taskId + ':' + item.seq;
const chronological = (a, b) => a.at.localeCompare(b.at) || a.order - b.order || a.seq - b.seq;

async function loadConversation() {
  const project = selectedProject();
  if (!project) return;
  const revision = projectVersion;
  const path = 'conversation?projectId=' + encodeURIComponent(project);
  const readPage = async url => {
    try {
      return await api(url);
    } catch (error) {
      if (revision === projectVersion && [403, 404].includes(error.status)) resetConversation();
      throw error;
    }
  };
  let page = await readPage(path);
  if (revision !== projectVersion) return;
  const checkDevice = data => {
    if (data.deviceId !== active?.deviceId) {
      connected = false;
      resetConversation();
      throw new PhoneError('设备已变化，请重新连接。');
    }
  };
  checkDevice(page);
  const latest = page.latestTask;
  const items = [...page.items];
  const open = new Map(page.questions.map(item => [eventKey(item), item]));
  const running = new Map(page.stoppable.map(item => [item.id, item]));
  for (let index = 1; index < historyPages && page.nextCursor; index++) {
    page = await readPage(path + '&cursor=' + encodeURIComponent(page.nextCursor));
    if (revision !== projectVersion) return;
    checkDevice(page);
    items.push(...page.items);
    for (const item of page.questions) open.set(eventKey(item), item);
    for (const item of page.stoppable) running.set(item.id, item);
  }
  timeline = items;
  questions = [...open.values()].sort(chronological).reverse();
  stoppable = [...running.values()];
  latestTask = latest;
  nextCursor = page.nextCursor;
  loadedProject = project;
  const prepend = loadedPages > 0 && historyPages > loadedPages;
  loadedPages = historyPages;
  renderThread(prepend);
  renderTaskActions();
}

async function recheckReply() {
  if (!context) return;
  const target = context;
  if (!target.taskId) {
    target.allowed = target.action === 'create' && Boolean(projectFor(target.projectId));
    return;
  }
  if (target.projectId && !projectFor(target.projectId)) {
    target.allowed = false;
    return;
  }
  if (target.kind === 'answer' && decisionClosed(target)) {
    target.allowed = false;
    return;
  }
  if (target.kind === 'answer' && loadedProject === target.projectId && questions.some(item =>
    item.taskId === target.taskId && item.data.decisionId === target.decisionId)) {
    target.allowed = true;
    return;
  }
  try {
    const task = await api(pathFor(target.taskId));
    if (context !== target) return;
    if (!target.projectId && projectFor(task.projectId)) {
      target.projectId = task.projectId;
      if (selectedProject() !== task.projectId) {
        el('project').value = task.projectId;
        resetConversation();
        void refresh();
      }
      scheduleDraft();
    }
    target.allowed = task.projectId === target.projectId &&
      (target.action !== 'messages' || task.canControl === true && ['queued', 'running', 'waiting_input'].includes(task.state)) &&
      (target.kind !== 'answer' || task.activeDecision?.decisionId === target.decisionId);
  } catch (error) {
    if (![403, 404].includes(error.status)) throw error;
    if (context === target) target.allowed = false;
  }
}

function renderTaskActions() {
  const mode = health?.projects.find(item => item.projectId === selectedProject())?.networkMode;
  el('networkScope').hidden = !networkScope(mode);
  message('networkText', networkScope(mode));
  const stopping = new Set(queue.pending.filter(item => !item.problem && item.action === 'cancel').map(item => item.target));
  const items = stoppable.filter(item => !stopping.has(item.id));
  const panel = el('taskActions');
  const signature = JSON.stringify(items);
  if (panel.dataset.items === signature) return;
  panel.dataset.items = signature;
  panel.replaceChildren(...items.map(item =>
    button('停止「' + item.text + '」', () => void run(() => taskControl('cancel', item.id)))));
}

function networkScope(mode) {
  return {standard: '标准模式下，智能体的网络访问不受限制。',
    strict: '严格模式下，智能体的网络访问受限。'}[mode] || '';
}

async function showTaskInfo(id) {
  const current = version, revision = projectVersion;
  await verifyDelivery(scope());
  const task = await api(pathFor(id));
  if (current !== version || revision !== projectVersion || !unlocked()) return;
  const details = el('taskDetails');
  details.replaceChildren();
  const checks = task.result?.checks || [];
  const names = {'Project validation': '项目验证', 'Claude Code review': '智能体审阅',
    'Codex review': '智能体审阅'};
  const outcomes = {passed: '通过', failed: '失败', skipped: '跳过'};
  for (const check of checks) {
    details.append(node('p', (names[check.name] || '验证') + '：' + (outcomes[check.status] || '待确认')));
  }
  if (task.reasonCode && reasons[task.reasonCode]) details.append(node('p', reasons[task.reasonCode]));
  const network = networkScope(task.networkMode);
  if (network) details.append(node('p', network));
  if (task.canRetry) {
    details.append(button('重试', () => void run(() => taskControl('retry', task.taskId))));
  }
  if (!details.childElementCount) details.append(node('p', '暂无其他记录。'));
  if (!el('taskInfo').open) el('taskInfo').showModal();
}

async function renderQueue() {
  if (!unlocked()) return;
  const current = version, read = ++queueRead;
  const fresh = await db.queueFor(scope());
  if (!unlocked() || current !== version || read !== queueRead) return;
  const prior = new Map(queue.pending.map(item => [item.requestId, item]));
  for (const entry of fresh.received) {
    const pending = prior.get(entry.requestId);
    if (pending?.body.text) echoes.set(entry.requestId, {...pending, receipt: entry.receipt});
  }
  queue = fresh;
  renderThread();
  renderTaskActions();
  if (el('options').open) renderQueueMenu();
  controls();
}

async function editQueued(item) {
  const text = prompt('编辑待发消息', item.body.text);
  if (text === null) return;
  if (!validText(text)) throw new PhoneError('消息太长或无法发送。');
  const requestId = crypto.randomUUID();
  const replacement = {...item, requestId, body: {...item.body, requestId, text}};
  if (!await db.revise(item.scope, item, replacement)) {
    throw new PhoneError('消息已开始发送。');
  }
  notify();
  await renderQueue();
  void flush();
}

async function editFailed(item) {
  if (scope() !== item.scope || !unlocked() || submitting || speech.recording()) return;
  if (el('draft').value.trim() && !confirm('替换当前草稿？')) return;
  const action = item.action;
  const {kind, decisionId, parentTaskId} = item.body;
  const projectId = item.projectId || item.body.projectId;
  const knownProject = projectFor(projectId);
  context = {action, kind, decisionId, projectId, taskId: item.target || parentTaskId, editedFailure: true,
    allowed: item.problemCode === 'DECISION_STALE' ? false : null};
  if (knownProject && selectedProject() !== projectId) {
    el('project').value = projectId;
    resetConversation();
  }
  el('draft').value = item.body.text;
  if (el('options').open) el('options').close();
  controls();
  el('draft').focus();
  await saveDraft();
  if (context?.allowed === null) void refresh();
}

async function withdraw(item) {
  if (!confirm(item.attempted && !item.problem ? '主机可能已收件。仍要移除本机记录？' : '移除这条待发记录？')) return;
  if (!await db.revise(item.scope, item, null)) throw new PhoneError('本机记录已变化。');
  notify();
  await renderQueue();
}

function renderQueueMenu() {
  const panel = el('outbox');
  const signature = JSON.stringify(queue);
  if (panel.dataset.items === signature) return;
  panel.dataset.items = signature;
  const pending = queue.pending.map(item => {
    const row = document.createElement('li');
    row.append(node('p', item.body.text || item.label),
      node('small', item.problem ? '未发送。' + item.problem : item.attempted ? '等待主机收件确认' : '保存在本机，待发送'));
    if (item.body.text && (item.problem || !item.attempted)) {
      row.append(button(item.problem ? '再编辑' : '编辑', () => void run(() =>
        item.problem ? editFailed(item) : editQueued(item))));
    }
    row.append(button('移除', () => void run(() => withdraw(item))));
    return row;
  });
  const received = queue.received.slice(0, 10).map(item => node('li', item.label + ' · 主机已收件'));
  panel.replaceChildren(...pending, ...received);
  el('queueMenu').hidden = !pending.length && !received.length;
  el('exportQueue').hidden = !pending.length;
  el('clearLogout').hidden = !pending.length;
}

function pendingProject(item, taskIds) {
  const project = item.projectId || item.body.projectId;
  if (project) return project === selectedProject();
  return taskIds.has(item.target) || projects.length === 1 || Boolean(item.problem);
}

function renderThread(prepend = false) {
  const keyed = new Map([...timeline, ...questions].map(item => [eventKey(item), item]));
  const messages = [...keyed.values()];
  const taskIds = new Set([...messages.map(item => item.taskId), ...stoppable.map(item => item.id)]);
  const sent = new Set(messages.map(item => item.requestId));
  for (const id of echoes.keys()) if (sent.has(id)) echoes.delete(id);
  const local = [...queue.pending, ...echoes.values()].filter(item =>
    !sent.has(item.requestId) && (item.body.text || item.problem) && pendingProject(item, taskIds));
  const open = openQuestions();
  const working = stoppable.some(item => item.state === 'running');
  const signature = JSON.stringify([messages, open, local, nextCursor, working]);
  if (signature === viewSignature) return;
  viewSignature = signature;
  const history = el('history');
  const before = history.scrollHeight, top = history.scrollTop;
  const atBottom = before - top - history.clientHeight < 72;
  const first = el('thread').firstElementChild?.dataset.event;
  const openIds = new Set(open.map(item => item.data.decisionId));
  messages.sort(chronological);
  local.sort((a, b) => a.order - b.order);
  const bubbles = [...messages.map(item => renderMessage(item, openIds)).filter(Boolean), ...local.map(renderPending)];
  if (working) bubbles.push(Object.assign(node('div', '正在处理…'), {className: 'bubble progress'}));
  el('thread').replaceChildren(...bubbles);
  el('older').hidden = !nextCursor;
  if (jumpToLatest || atBottom && !prepend) history.scrollTop = history.scrollHeight;
  else if (first && first !== el('thread').firstElementChild?.dataset.event) {
    history.scrollTop = top + history.scrollHeight - before;
  }
  jumpToLatest = false;
}

function renderMessage(item, openIds) {
  const {type, data} = item;
  const mine = ['prompt', 'message_added', 'decision_answered'].includes(type);
  const text = data.text || data.question || data.summary || reasons[data.reasonCode] ||
    (type === 'state_changed' && {failed: '处理失败。', interrupted: '处理已中断。', canceled: '已停止。'}[data.state]);
  if (!text) return null;
  const withInfo = type === 'result' || type === 'state_changed' && ['failed', 'interrupted'].includes(data.state);
  const bubble = node('div', withInfo ? '' : text);
  bubble.className = 'bubble' + (mine ? ' mine' : type === 'progress' ? ' progress' : '');
  bubble.dataset.event = eventKey(item);
  if (withInfo) {
    const details = button(text, () => void run(() => showTaskInfo(item.taskId)));
    details.className = 'bubble-info';
    details.setAttribute('aria-haspopup', 'dialog');
    bubble.append(details);
  }
  if (type === 'decision_opened' && openIds.has(data.decisionId) && data.choices.length) {
    const choices = document.createElement('div');
    choices.className = 'choices';
    choices.append(...data.choices.map(choice => button(choice, () => void send(choice, item))));
    bubble.append(choices);
  }
  for (const file of item.downloads || []) {
    const link = node('a', '下载 ' + file.name);
    link.className = 'download';
    link.href = '/v1/' + pathFor(item.taskId) + '/artifacts/' + encodeURIComponent(file.artifactId);
    link.download = '';
    bubble.append(link);
  }
  return bubble;
}

function renderPending(item) {
  const bubble = node('div', item.body.text?.trim() ? item.body.text : '');
  bubble.className = 'bubble mine';
  if (item.problem) {
    const info = node('div', '未发送。' + item.problem);
    info.className = 'unsent';
    if (item.body.text?.trim()) info.append(button('再编辑', () => void run(() => editFailed(item))));
    info.append(button('移除', () => void run(() => withdraw(item))));
    bubble.append(info);
  }
  return bubble;
}


function savePairing(value) {
  pairing = value;
  try {
    if (pairing) sessionStorage.setItem('agentset-pairing', JSON.stringify(pairing));
    else sessionStorage.removeItem('agentset-pairing');
  } catch { /* The running tab can still complete the pairing. */ }
  el('pairPending').hidden = !pairing?.pending;
  controls();
  message('pairingId', pairing?.pending ? '请管理员批准：' + pairing.body.pairingId : '');
}

async function requestPair(event) {
  event.preventDefault();
  const invite = el('code').value.trim();
  const deviceLabel = el('deviceLabel').value.trim();
  if (!invite || !deviceLabel) return;
  if (!pairing || pairing.body.invite !== invite || pairing.body.deviceLabel !== deviceLabel) {
    const proof = btoa(String.fromCharCode(...crypto.getRandomValues(new Uint8Array(32))))
      .replaceAll('+', '-').replaceAll('/', '_').replace(/=+$/, '');
    savePairing({body: {invite, deviceLabel, proof, pairingId: crypto.randomUUID()},
      expires: Date.now() + 600000});
  }
  const sent = pairing;
  try {
    const result = await api('pair', sent.body, null);
    if (pairing !== sent || result.pairingId !== sent.body.pairingId) return;
    const {pairingId, proof} = sent.body;
    savePairing({body: {pairingId, proof}, pending: true, expires: Date.parse(result.expiresAt)});
    el('code').value = '';
    showError();
    el('finishPair').focus();
  } catch (error) {
    if (error.code === 'PAIR_INVALID') savePairing(null);
    showError(errorText(error));
  }
}

async function finishPair() {
  if (!pairing?.pending) return;
  const {pairingId, proof} = pairing.body;
  el('finishPair').disabled = true;
  try {
    const result = await api('pair/complete', {pairingId, proof}, null);
    const auth = await api('session');
    if (result.deviceId !== auth.deviceId) throw new PhoneError('设备身份与配对记录不一致。');
    savePairing(null);
    await adopt(auth, false, true);
    showError();
    await refresh();
  } catch (error) {
    if (error.code === 'PAIR_INVALID') savePairing(null);
    showError(errorText(error));
    setTimeout(() => { el('finishPair').disabled = false; }, Math.max(1000, error.retryAfter || 0));
    return;
  }
  el('finishPair').disabled = false;
}

async function chooseDevice() {
  await run(async () => {
    const auth = await api('session');
    if (!candidate || db.scopeFor(auth) !== db.scopeFor(candidate)) throw new PhoneError('当前身份已变化，请重新验证。');
    if (await adopt(auth, true, true)) {
      notify();
      await refresh();
    }
  });
}

async function logout(localOnly = false, clearPending = false) {
  if (unlocked()) await saveDraft();
  const expected = scope();
  if (!active?.logoutPending && !await lock('local', !localOnly, expected, clearPending)) {
    throw new PhoneError('设备状态已变化，请重试。');
  }
  if (localOnly || !navigator.onLine) return;
  try {
    const auth = await api('session');
    if (db.scopeFor(auth) !== expected) throw new PhoneError('当前设备身份已变化，已锁定本机记录。');
    await api('logout', {}, auth);
  } catch (error) {
    if (error.status !== 401) throw error;
  }
  await lock('auth', false, expected);
  showError();
}

async function run(work) {
  try { await work(); } catch (error) { await handle(error, false); }
}

async function readLocal() {
  const next = await db.identity();
  const changed = scope() !== next?.scope || active?.locked !== next?.locked;
  if (!changed) return;
  active = next;
  candidate = null;
  session = null;
  connected = false;
  clearView();
  if (unlocked()) {
    projects = active.projects;
    await openScope();
  }
}

async function foreground() {
  if (document.hidden) return;
  await readLocal();
  await renderQueue();
  await refresh();
}

el('draft').oninput = onDraftInput;
el('project').onchange = () => {
  rememberProject();
  resetConversation();
  controls();
  scheduleDraft();
  void refresh();
};
el('discardTarget').onclick = () => {
  context = {action: 'create', projectId: selectedProject(), allowed: true};
  controls();
  scheduleDraft();
  el('draft').focus();
};
el('sendForm').onsubmit = event => { event.preventDefault(); void send(); };
el('older').onclick = async () => {
  if (!connected || !nextCursor || el('older').disabled) return;
  const revision = projectVersion;
  historyPages++;
  el('older').disabled = true;
  try {
    await refresh();
  } finally {
    if (revision === projectVersion) el('older').disabled = false;
  }
};
el('pairForm').onsubmit = event => void requestPair(event);
el('finishPair').onclick = () => void finishPair();
el('cancelPair').onclick = () => { savePairing(null); showError(); el('code').focus(); };
el('switchDevice').onclick = () => void chooseDevice();
el('unlock').onclick = () => void run(async () => {
  await adopt(await api('session'), false, true);
  notify();
  await refresh();
});
el('finishLogout').onclick = () => void run(() => logout());
el('menu').onclick = () => void run(menu);
el('restoreDrafts').onclick = () => { el('draftChoices').hidden = !el('draftChoices').hidden; };
el('localLock').onclick = () => { el('options').close(); void run(() => logout(true)); };
el('keepLogout').onclick = () => { el('options').close(); void run(() => logout()); };
el('clearLogout').onclick = () => {
  if (!confirm('退出并清除本机待发记录？已送达主机的消息仍会保留。')) return;
  el('options').close();
  void run(() => logout(false, true));
};
el('exportQueue').onclick = () => void run(async () => {
  const current = version;
  const operations = await db.exportPending(scope());
  if (current === version && unlocked()) downloadText('phone-outbox.json', {operations});
});

channel?.addEventListener('message', () => void run(async () => {
  await readLocal();
  await renderQueue();
  void flush();
}));
window.addEventListener('focus', () => void run(foreground));
window.addEventListener('offline', () => { connected = false; controls(); });
window.addEventListener('online', () => { retryAt = 0; void run(foreground); });
document.addEventListener('visibilitychange', () => {
  if (document.hidden) {
    void saveDraft();
    if (lease) void db.release(lease.scope, lease.token).catch(() => {});
  } else {
    void run(foreground);
  }
});
window.addEventListener('pagehide', () => {
  void saveDraft();
  if (lease) void db.release(lease.scope, lease.token).catch(() => {});
});
window.visualViewport?.addEventListener('resize', () => {
  const viewport = window.visualViewport;
  const height = viewport.scale === 1 && viewport.height < window.innerHeight - 80 ? viewport.height + 'px' : '';
  const history = el('history');
  const atBottom = history.scrollHeight - history.scrollTop - history.clientHeight < 72;
  el('work').style.setProperty('--chat-height', height);
  if (atBottom) history.scrollTop = history.scrollHeight;
});

async function init() {
  if ('serviceWorker' in navigator) navigator.serviceWorker.register('/service-worker.js').catch(() => {});
  try {
    const saved = JSON.parse(sessionStorage.getItem('agentset-pairing'));
    savePairing(saved?.expires > Date.now() ? saved : null);
  } catch { /* Pairing can still start if this browser could not save the claim. */ }
  try {
    await readLocal();
  } finally {
    if (!navigator.onLine) {
      booting = false;
      controls();
    }
  }
  await refresh();
}

setInterval(() => {
  if (pairing && pairing.expires <= Date.now()) savePairing(null);
  if (document.hidden) return;
  if (!unlocked() && !el('work').hidden) {
    session = null;
    connected = false;
    clearView();
  }
  if (!navigator.onLine) return;
  if (Date.now() >= pollAt) void run(foreground);
  else void flush();
}, 1500);
void run(init);

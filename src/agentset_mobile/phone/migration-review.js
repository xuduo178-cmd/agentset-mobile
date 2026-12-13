import {identity, scopeFor} from './outbox.js';
import {acceptLegacy, downloadText, parseLegacy, readLegacy, reviewLegacy} from './migration.js';

const el = id => document.getElementById(id);
const node = (tag, text) => Object.assign(document.createElement(tag), {textContent: text});
const channel = typeof BroadcastChannel === 'function' ? new BroadcastChannel('agentset-phone') : null;
let packet, busy = false;

class ReviewError extends Error {}

async function read(path) {
  const response = await fetch('/v1/' + path, {credentials: 'same-origin', cache: 'no-store',
    redirect: 'error', signal: AbortSignal.timeout(8000)});
  if (!response.ok) throw new ReviewError('请先连接手机，再审阅旧记录。');
  return response.json();
}

async function verifiedScope() {
  const active = await identity();
  if (!active) throw new ReviewError('请先连接手机，再审阅旧记录。');
  if (active.locked || Date.parse(active.expiresAt) <= Date.now()) {
    throw new ReviewError('请在对话页连接或解锁手机。');
  }
  if (active.scope !== scopeFor(await read('session'))) {
    throw new ReviewError('设备已变化，请在对话页重新连接。');
  }
  return active.scope;
}

async function run(work) {
  if (busy) return;
  busy = true;
  try {
    await work();
  } catch (error) {
    el('legacyReview').hidden = true;
    el('legacyRows').replaceChildren();
    el('migrationStatus').textContent = error instanceof ReviewError ? error.message : '无法读取记录，请重试。';
  } finally {
    busy = false;
  }
}

async function review(source, status) {
  const scope = await verifiedScope();
  const {items} = await read('projects');
  const rows = await reviewLegacy(source, scope);
  if (await verifiedScope() !== scope) throw new ReviewError('设备已变化，请重新读取。');
  packet = source;
  const select = el('migrationProject');
  const previous = select.value;
  select.replaceChildren(...items.filter(item => item.enabled && item.permissions.includes('create'))
    .map(item => Object.assign(node('option', item.name), {value: item.id})));
  if (Array.from(select.options).some(option => option.value === previous)) select.value = previous;
  el('migrationStatus').textContent = status || (rows.length ? '请选择要确认的记录。' : '没有找到旧记录。');
  el('legacyRows').replaceChildren(...rows.map(renderRow));
  el('legacyReview').hidden = !rows.length;
}

function renderRow(row) {
  const labels = {review: '待核对', delivered: '旧主机已收件', corrupt: '无法读取，可导出核对', recorded: '已记录'};
  const card = document.createElement('details');
  const text = typeof row.text === 'string' && row.text.trim() ? row.text : '旧记录';
  card.append(node('summary', text.slice(0, 65) + ' · ' + labels[row.status]), node('p', text));
  if (row.status === 'review' && row.parent) {
    card.append(node('p', '此记录关联旧任务，请导出核对后手动撰写。'));
  } else if (row.status === 'review' || row.status === 'delivered') {
    const importButton = node('button', row.status === 'review' ? '确认未收件并加入待发' : '记录旧回执');
    importButton.onclick = () => void run(() => importRow(row));
    card.append(importButton);
  }
  return card;
}

async function importRow(row) {
  if (await verifiedScope() !== row.marker.scope) throw new ReviewError('设备已变化，请重新读取。');
  let operation = null;
  if (row.status === 'review') {
    const projectId = el('migrationProject').value;
    const {items} = await read('projects');
    const target = items.find(item => item.id === projectId && item.enabled && item.permissions.includes('create'));
    if (!target) throw new ReviewError('请选择可发送的项目。');
    if (!confirm('已核对旧主机未收件，并发送到「' + target.name + '」？')) return;
    const requestId = crypto.randomUUID();
    operation = {scope: row.marker.scope, requestId, action: 'create', target: null,
      body: {requestId, projectId, text: row.text}, projectId, label: '迁移消息',
      createdAt: new Date().toISOString()};
  }
  if (await verifiedScope() !== row.marker.scope) throw new ReviewError('设备已变化，请重新读取。');
  if (!await acceptLegacy(row, operation)) throw new ReviewError('记录已处理或设备已锁定，请重新读取。');
  channel?.postMessage('changed');
  await review(packet, operation ? '已加入待发。返回对话后发送。' : '已记录旧回执。');
}

el('findLegacy').onclick = () => void run(() => review(readLegacy()));
el('readExport').onclick = () => void run(() => review(parseLegacy(el('migrationText').value)));
el('exportLegacy').onclick = () => void run(() => downloadText('legacy-outbox.json', packet || readLegacy()));
channel?.addEventListener('message', () => {
  if (packet && !busy) void run(() => review(packet));
});

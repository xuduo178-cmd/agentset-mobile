const DB_NAME = 'agentset-phone';
const LEASE_MS = 12000;

export const scopeFor = ({hostId, deviceId}) => JSON.stringify([location.origin, hostId, deviceId]);

function result(request) {
  return new Promise((resolve, reject) => {
    request.onsuccess = () => resolve(request.result);
    request.onerror = () => reject(request.error);
  });
}

function open() {
  const request = indexedDB.open(DB_NAME, 1);
  request.onupgradeneeded = () => {
    const db = request.result;
    db.createObjectStore('meta');
    db.createObjectStore('leases');
    db.createObjectStore('drafts', {keyPath: ['scope', 'id']});
    db.createObjectStore('operations', {keyPath: ['scope', 'requestId']}).createIndex('scope', 'scope');
    db.createObjectStore('receipts', {keyPath: ['scope', 'requestId']}).createIndex('scope', 'scope');
    db.createObjectStore('imports', {keyPath: ['scope', 'id']});
  };
  return result(request);
}

async function transaction(names, mode, work) {
  const db = await open();
  try {
    const tx = db.transaction(names, mode, {durability: mode === 'readwrite' ? 'strict' : 'default'});
    const completed = new Promise((resolve, reject) => {
      tx.oncomplete = resolve;
      tx.onabort = () => reject(tx.error || new Error('IndexedDB transaction aborted.'));
    });
    const stores = Object.fromEntries(names.map(name => [name, tx.objectStore(name)]));
    let value;
    try {
      value = await work(stores);
    } catch (error) {
      try { tx.abort(); } catch { /* Already ended. */ }
      await completed.catch(() => {});
      throw error;
    }
    await completed;
    return value;
  } finally {
    db.close();
  }
}

const read = (names, work) => transaction(names, 'readonly', work);
const write = (names, work) => transaction(names, 'readwrite', work);

export const identity = () => read(['meta'], ({meta}) => result(meta.get('active')));

export function setIdentity(next, expected, clearPending = false) {
  const tables = clearPending ? ['meta', 'operations'] : ['meta'];
  return write(tables, async ({meta, operations}) => {
    const current = await result(meta.get('active'));
    if (current?.revision !== expected) return false;
    meta.put({...next, revision: crypto.randomUUID()}, 'active');
    if (clearPending) {
      const keys = await result(operations.index('scope').getAllKeys(next.scope));
      for (const key of keys) operations.delete(key);
    }
    return true;
  });
}

function allows(active, scope) {
  return active?.scope === scope && !active.locked && Date.parse(active.expiresAt) > Date.now();
}

const decisionKey = ({scope, target, body}) => ['closedDecision', scope, target, body.decisionId];
const staleAnswer = item => item.body.kind === 'answer' && item.problemCode === 'DECISION_STALE';
const sameAnswer = (item, answer) => item.body.kind === 'answer' && item.target === answer.target &&
  item.body.decisionId === answer.body.decisionId;

function rememberClosedDecision(meta, item) {
  meta.put({taskId: item.target, decisionId: item.body.decisionId, problem: item.problem}, decisionKey(item));
}

export const draftAt = (scope, id) => read(['drafts'], ({drafts}) => result(drafts.get([scope, id])));

export function draftsFor(scope) {
  // Draft IDs are strings. An array sorts after all strings in an IndexedDB key.
  const keys = IDBKeyRange.bound([scope], [scope, []]);
  return read(['drafts', 'meta'], async ({drafts, meta}) => {
    if (!allows(await result(meta.get('active')), scope)) return [];
    return result(drafts.getAll(keys));
  });
}

export function saveDraft(draft) {
  return write(['drafts', 'meta'], async ({drafts, meta}) => {
    if (!allows(await result(meta.get('active')), draft.scope)) return false;
    drafts.put(draft);
    return true;
  });
}

export function enqueue(operation, draft) {
  return write(['drafts', 'operations', 'receipts', 'meta'], async ({drafts, operations, receipts, meta}) => {
    if (!allows(await result(meta.get('active')), operation.scope)) return false;
    if (operation.body.kind === 'answer') {
      if (await result(meta.get(decisionKey(operation)))) return 'decisionClosed';
      const pending = await result(operations.index('scope').getAll(operation.scope));
      const answers = pending.filter(item => sameAnswer(item, operation));
      if (answers.some(staleAnswer)) return 'decisionClosed';
      if (answers.some(item => !item.problem)) return 'alreadyAnswered';
      const received = await result(receipts.index('scope').getAll(operation.scope));
      if (received.some(item => item.target === operation.target && item.decisionId === operation.body.decisionId)) {
        return 'alreadyAnswered';
      }
    }
    const order = (await result(meta.get('order')) || 0) + 1;
    meta.put(order, 'order');
    operations.add({...operation, order});
    if (draft) drafts.delete([draft.scope, draft.id]);
    return true;
  });
}

export function revise(scope, entry, replacement) {
  return write(['operations', 'meta'], async ({operations, meta}) => {
    if (!allows(await result(meta.get('active')), scope)) return false;
    const item = await result(operations.get([scope, entry.requestId]));
    if (!item || replacement && (item.attempted || item.problem) ||
        item.attempted && !item.problem && !entry.attempted) return false;
    if (staleAnswer(item)) rememberClosedDecision(meta, item);
    if (replacement) operations.add({...replacement, order: item.order});
    operations.delete([scope, entry.requestId]);
    return true;
  });
}

export function queueFor(scope) {
  const markerRange = IDBKeyRange.bound(['closedDecision', scope], ['closedDecision', scope, []]);
  return read(['operations', 'receipts', 'meta'], async ({operations, receipts, meta}) => {
    const pending = (await result(operations.index('scope').getAll(scope))).sort((a, b) => a.order - b.order);
    const received = (await result(receipts.index('scope').getAll(scope))).sort((a, b) => b.order - a.order);
    const closedDecisions = await result(meta.getAll(markerRange));
    for (const item of pending.filter(staleAnswer)) {
      closedDecisions.push({taskId: item.target, decisionId: item.body.decisionId});
    }
    return {pending, received, closedDecisions};
  });
}

export function exportPending(scope) {
  return read(['operations'], ({operations}) =>
    result(scope ? operations.index('scope').getAll(scope) : operations.getAll()));
}

export function acquire(scope, token) {
  return write(['leases', 'meta'], async ({leases, meta}) => {
    if (!allows(await result(meta.get('active')), scope)) return false;
    const lease = await result(leases.get(scope));
    const now = Date.now();
    if (lease?.until > now) return false;
    leases.put({token, until: now + LEASE_MS}, scope);
    return true;
  });
}

export function release(scope, token) {
  return write(['leases'], async ({leases}) => {
    if ((await result(leases.get(scope)))?.token === token) leases.delete(scope);
  });
}

function withLease(scope, token, names, work) {
  return write(['meta', 'leases', ...names], async stores => {
    const {leases, meta} = stores;
    if (!allows(await result(meta.get('active')), scope)) return null;
    const lease = await result(leases.get(scope));
    const now = Date.now();
    if (lease?.token !== token || lease.until <= now) return null;
    leases.put({token, until: now + LEASE_MS}, scope);
    return work(stores);
  });
}

export const renew = (scope, token) => withLease(scope, token, [], () => true);

export function claim(scope, token, requestId) {
  return withLease(scope, token, ['operations'], async ({operations, meta}) => {
    const item = await result(operations.get([scope, requestId]));
    if (!item || item.problem) return null;
    if (item.body.kind === 'answer') {
      let closed = await result(meta.get(decisionKey(item)));
      if (!closed) {
        const pending = await result(operations.index('scope').getAll(scope));
        closed = pending.find(entry => staleAnswer(entry) && sameAnswer(entry, item));
      }
      if (closed) {
        operations.put({...item, problem: closed.problem, problemCode: 'DECISION_STALE'});
        return null;
      }
    }
    item.attempted = true;
    operations.put(item);
    return item;
  });
}

export function settle(scope, token, requestId, {receipt, problem, problemCode}) {
  return withLease(scope, token, ['operations', 'receipts'], async ({operations, receipts, meta}) => {
    const key = [scope, requestId];
    const item = await result(operations.get(key));
    if (!item?.attempted) return false;
    if (receipt) {
      const answer = item.body.kind === 'answer' ? {target: item.target, decisionId: item.body.decisionId} : {};
      receipts.add({scope, requestId, receipt, order: item.order, label: item.label, ...answer});
      operations.delete(key);
    } else {
      const failed = {...item, problem, problemCode};
      if (staleAnswer(failed)) rememberClosedDecision(meta, failed);
      operations.put(failed);
    }
    return true;
  });
}

export function imported(scope, id) {
  return read(['imports'], ({imports}) => result(imports.get([scope, id])));
}

export function recordImport(marker, operation = null) {
  return write(['imports', 'operations', 'meta'], async ({imports, operations, meta}) => {
    if (!allows(await result(meta.get('active')), marker.scope)) return false;
    if (await result(imports.get([marker.scope, marker.id]))) return false;
    imports.add(marker);
    if (operation) {
      const order = (await result(meta.get('order')) || 0) + 1;
      meta.put(order, 'order');
      operations.add({...operation, order});
    }
    return true;
  });
}

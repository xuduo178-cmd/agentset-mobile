import {imported, recordImport} from './outbox.js';

const FORMAT = 'agentset-legacy-outbox-v1';
const PREFIX = 'agentset-mobile-v1:';
const MAX_EXPORT = 1024 * 1024;

export function readLegacy() {
  const prefix = PREFIX + location.origin + ':';
  const records = [];
  const keys = Object.keys(localStorage).filter(key => key.startsWith(prefix) &&
    /:(?:queue|draft)(?::recovery:\d+)?$/.test(key));
  for (const key of keys) {
    const raw = localStorage.getItem(key);
    const kind = key.includes(':draft') ? 'draft' : 'queue';
    try {
      const parsed = JSON.parse(raw);
      const entries = kind === 'draft' ? [parsed] : parsed;
      if (!Array.isArray(entries)) throw new Error('Invalid queue');
      for (const data of entries) records.push({key, kind, data});
    } catch {
      records.push({key, kind: 'corrupt', data: raw});
    }
  }
  return {format: FORMAT, origin: location.origin, records};
}

export function parseLegacy(text) {
  if (text.length > MAX_EXPORT) throw new Error('导出的记录太大，请分批核对。');
  const packet = JSON.parse(text);
  const origin = new URL(packet.origin);
  if (packet.format !== FORMAT || !['http:', 'https:'].includes(origin.protocol) ||
      origin.origin !== packet.origin || !Array.isArray(packet.records) ||
      !packet.records.every(row => row && typeof row.key === 'string' &&
        row.key.startsWith(PREFIX + packet.origin + ':') && ['queue', 'draft', 'corrupt'].includes(row.kind))) {
    throw new Error('无法读取旧记录的导出格式。');
  }
  return packet;
}

export function downloadText(filename, data) {
  const url = URL.createObjectURL(new Blob([JSON.stringify(data, null, 2)], {type: 'application/json'}));
  const link = document.createElement('a');
  link.href = url;
  link.download = filename;
  link.click();
  setTimeout(() => URL.revokeObjectURL(url), 3000);
}

async function markerId(origin, row) {
  const key = row.key.replace(/:recovery:\d+$/, '');
  const item = row.kind === 'queue' && typeof row.data?.requestId === 'string' && row.data.requestId
    ? row.data.requestId : JSON.stringify(row.data);
  const input = new TextEncoder().encode(JSON.stringify([origin, key, item]));
  const hash = new Uint8Array(await crypto.subtle.digest('SHA-256', input));
  return Array.from(hash, byte => byte.toString(16).padStart(2, '0')).join('');
}

export async function reviewLegacy(packet, scope) {
  const rows = [];
  for (const row of packet.records) {
    const id = await markerId(packet.origin, row);
    const text = row.data?.text;
    const textValid = typeof text === 'string' && text.trim() &&
      (!text.isWellFormed || text.isWellFormed()) && new TextEncoder().encode(text).length <= 16 * 1024;
    const validShape = row.kind === 'draft' ? row.data?.parent == null || typeof row.data.parent === 'string'
      : typeof row.data?.requestId === 'string' && !!row.data.requestId &&
        (row.data.parentId == null || typeof row.data.parentId === 'string');
    let status = 'review';
    if (!textValid || !validShape || row.kind === 'corrupt') status = 'corrupt';
    if (row.kind === 'queue' && (row.data?.savedId || row.data?.announced === true || row.data?.acknowledged === true))
      status = 'delivered';
    // A backup or an old queue entry with no receipt may still have reached the old host.
    const marker = {scope, id, origin: packet.origin, entry: row};
    if (await imported(scope, id)) status = 'recorded';
    rows.push({marker, status, text, parent: row.data?.parentId || row.data?.parent});
  }
  return rows;
}

export function acceptLegacy(row, operation) {
  return recordImport({...row.marker, resolution: operation ? 'confirmed_unsent' : row.status}, operation);
}

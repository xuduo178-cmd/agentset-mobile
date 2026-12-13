import {downloadText, readLegacy} from './migration.js';

document.getElementById('export').onclick = () => {
  const status = document.getElementById('status');
  try {
    const packet = readLegacy();
    document.getElementById('exportText').value = JSON.stringify(packet, null, 2);
    status.textContent = '本机记录数：' + packet.records.length;
    if (packet.records.length) downloadText('legacy-outbox.json', packet);
  } catch {
    status.textContent = '无法读取此地址的本机记录。';
  }
};

# Phone migration

## Import allowlist

| Prototype file | Imported into | Reason |
| --- | --- | --- |
| `mobile/web/index.html` | `src/agentset_mobile/phone/index.html` | Source of the original pairing form and composer. |
| `mobile/web/style.css` | `src/agentset_mobile/phone/style.css` | Source of the original touch controls and focus styling. |
| `mobile/web/app.js` | `src/agentset_mobile/phone/app.js` and `voice.js` | Source of text-only DOM rendering and the browser speech controls. |

The phone uses the existing host service and its `/v1` routes. The installed shell has its own IndexedDB database. The legacy browser records stay in place for review and export.

## Upgrade at the same origin

1. Compare the old browser queue against the old host's tasks and receipts. A missing browser receipt can also mean the host committed the task and the response was lost.
2. Pair or unlock the phone at the same scheme, hostname and port. Open `/migration` and select **读取此地址的旧记录**.
3. Mark entries with receipts as reviewed. Select the destination project and confirm only entries that the old host did not receive. Confirmation records the import and queues the operation in one transaction. Return to the conversation to send.
4. Export ambiguous or damaged entries for review. For an entry linked to an old task, review its context and compose the equivalent message or follow-up in the correct project.

## Move to a different origin

Before switching, make the exporter available at `/migration-export` on the old private origin. The exporter loads its scripts and stylesheet from the same release under `/_phone/<release>/`. An operator can temporarily serve the exporter and its assets with an instance configured for the old origin. Keep the old task and receipt records readable while reconciling. If old paths overlap, reserve a brief export window and record the old host's receipts before switching the route.

On each browser and device, open the old export page and select **读取并导出旧记录**. Save the export with its receipt evidence. Pair at the new origin, open `/migration` and paste the export under **读取导出的记录**. Use the same reconciliation and project confirmation as for a same-origin upgrade. Keep export files private and delete them after reconciliation. The browser reads local records at the origin where they were stored.

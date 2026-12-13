# Phone–host API v1

All routes are same-origin under `/v1` over HTTPS. JSON is UTF-8. Responses use `Cache-Control: no-store` and JSON except for successful artifact downloads and empty logout responses. Mutations use `Content-Type: application/json`, exact expected Origin, and, after pairing, `X-CSRF-Token` tied to the session. Reject missing or unexpected Origin for mutations. Use a host-only cookie named `__Host-agentset_session` with `Path=/; Secure; HttpOnly; SameSite=Strict`. Never put authentication material in a URL. IDs are opaque strings unless specified. Times are RFC 3339 UTC. Integers are nonnegative JSON safe integers. Clients tolerate additive response fields and unknown event types. Requests reject unknown fields, duplicate JSON keys and invalid Unicode. Descriptions and messages are nonblank and at most 16 KiB each in UTF-8. Cap JSON requests at 64 KiB, published summaries and questions at 4 KiB and labels/choice text at 256 UTF-8 bytes. Security limits apply before parsing and can be tightened by host configuration.

## Pairing and readiness

The operator issues an invite with a cryptographically random secret of at least 128 bits, a default 10-minute lifetime and a project/permission ceiling. A phone generates `pairingId` as a UUID and `proof` as 32 random bytes encoded in unpadded base64url. Pairing and completion are rate limited, sensitive fields are excluded from logs, and the phone holds invitation/proof only while enrollment is in progress. Same claim/proof/body replays read the same pending record. A different claim for an already bound invite gets the same response as an invalid invite. The operator sees the pending label and matching pairing ID on the host and approves or rejects it locally. An approved identity and its effective grants cannot exceed the invitation's ceiling. A reclaim invite explicitly targets a single existing, unrevoked device. The enrollment expires with the invite. The host stores credential digests, and uses a replay-safe secret derivation or equivalent to issue the same cookie for the same enrolled claim until the first successful authenticated session read or enrollment expiry. Replaying enrollment cannot create more sessions or restore a revoked or expired session.

`POST /v1/pair` → `202 Accepted`

Request

```json
{"invite":"example-invitation-value","pairingId":"69d04b24-3d67-45ba-a4ff-88ff9d7db048","proof":"AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA","deviceLabel":"My phone"}
```

Response

```json
{"pairingId":"69d04b24-3d67-45ba-a4ff-88ff9d7db048","status":"pending","expiresAt":"2026-01-01T12:10:00Z"}
```

`POST /v1/pair/complete` → `200 OK` and session cookie when approved. Before approval, returns `409 PAIR_APPROVAL_PENDING` with `Retry-After`. A denied, expired or mismatched claim returns `PAIR_INVALID`. The example proof is illustrative. Generate real secrets as specified.

Request

```json
{"pairingId":"69d04b24-3d67-45ba-a4ff-88ff9d7db048","proof":"AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA"}
```

Response

```json
{"status":"paired","deviceId":"dev_example"}
```

`GET /v1/session` → `200 OK`. All later authenticated reads take the cookie. The same response supplies the current CSRF token after reload. Use an absolute session lifetime, seven days by default. The phone compares host and device ID with its local outbox before unlocking it.

```json
{"hostId":"host_example","hostLabel":"My task host","deviceId":"dev_example","deviceLabel":"My phone","expiresAt":"2026-01-08T12:01:00Z","csrfToken":"example-session-csrf-token"}
```

`POST /v1/logout` with `{}` → `204 No Content`. Expire the current session and clear the cookie. An authenticated request must pass CSRF. A repeat without a valid session can clear the cookie and return 204 after the same Origin check. Host revocation is a local command or equivalent local control and has no phone route.

`GET /v1/projects` → `200 OK`. Returns configured projects visible to the device, including temporarily disabled projects if task history is still authorized. The host bounds the total number of registered projects.

```json
{"items":[{"id":"proj_example","name":"Community website","enabled":true,"defaultAgent":"claude_code","permissions":["create","read_own","control_own"]}]}
```

Permissions are project scoped. `read_shared` and `control_shared` apply solely to cross-device shares explicitly configured on the host. A cross-device control grant also requires read access. Control permits messages, decisions, cancellation and retry. A device needs read access for task events and downloads. Creating a child requires create access on the project and access to its parent in the same project. Host scope changes are checked on every operation, including receipt replay. Use `404 NOT_FOUND` for inaccessible projects, tasks and artifacts. Use `403 FORBIDDEN` when the entity is already visible but the requested operation is outside its grant.

`GET /v1/health` → `200 OK` for an authenticated, reachable API even when the worker side is degraded. Only authorized project IDs are returned. `canAccept` is the intake capability, independent of `coordinator` and agent readiness. The phone can show that a request may wait. A stale probe becomes `unknown`. This route uses a cached host snapshot.

```json
{"canAccept":true,"coordinator":"ready","checkedAt":"2026-01-01T12:02:00Z","projects":[{"projectId":"proj_example","agent":"claude_code","agentState":"needs_login","reasonCode":"AGENT_AUTH_REQUIRED"}]}
```

Coordinator values are `ready`, `recovering`, `unavailable` and `unknown`. Agent states are `ready`, `needs_login`, `unavailable` and `unknown`. Agent names are `claude_code` and `codex`. Health and task reason codes are defined below. Use JSON null for absent optional response values where an example shows the field.

A project with a configured native adapter reports `networkMode` as `strict` or `standard` once the host publishes its configuration. Standard also returns `networkNotice` with a plain-language unrestricted-network warning. The last reported policy remains visible when readiness becomes stale. For a configured sequence, report Standard if either adapter uses Standard.

## Tasks and idempotency

Every task mutation includes its own client-generated UUID `requestId`. The idempotency namespace is the stable device ID and request ID across task creation, messages, cancel and retry, across sessions and restarts. Compare the validated semantic body, HTTP method and target route. JSON key order and absent versus null optional fields are equivalent. Preserve text exactly, including Unicode. Perform authorization first, then return the stored operation status and receipt for an exact replay, even after state advances. A different operation using the same ID returns `IDEMPOTENCY_CONFLICT`. A rejected mutation writes no operation receipt, except rate limiting or diagnostic records outside the operation namespace. A stored receipt confirms durable commit. The detail route provides current state.

`POST /v1/tasks` → `202 Accepted`. Optional `parentTaskId` refers to a visible `succeeded`, `failed` or `canceled` task in the same project. A parent in a nonfinal state returns `STATE_CONFLICT`.

Request

```json
{"requestId":"530011cf-8ac1-4b48-a5f6-e78cbe2a60fb","projectId":"proj_example","text":"Make this page easier to read on a phone.","parentTaskId":null}
```

Response

```json
{"requestId":"530011cf-8ac1-4b48-a5f6-e78cbe2a60fb","taskId":"tsk_example","state":"queued","createdAt":"2026-01-01T12:03:00Z","eventSeq":2}
```

`GET /v1/tasks?limit=25&cursor=…` → `200 OK`. Optional query `projectId` filters authorized results. List in descending immutable creation order with an opaque cursor bound to host, device, route and filters. A continuation excludes newer insertions above its boundary. Authorization is applied freshly, and the client restarts the list to see new or newly shared tasks. Default limit 25, maximum 100. For all cursor endpoints, `hasMore` signals whether another page was known to exist at read time. Bad or cross-scope cursors return `INVALID_CURSOR`.

```json
{"items":[{"taskId":"tsk_example","projectId":"proj_example","parentTaskId":null,"state":"waiting_input","text":"Make this page easier to read on a phone.","createdAt":"2026-01-01T12:03:00Z","updatedAt":"2026-01-01T12:04:00Z","lastEventSeq":4}],"nextCursor":null,"hasMore":false}
```

`GET /v1/conversation?projectId=…&cursor=…` → `200 OK`. Returns up to 50 visible events and a continuation cursor bound to the device and project. The first page includes the newest controllable open question and `latestTask`, the newest visible task's ID, state and control flag, when present. The phone uses these fields to route replies, notes and follow-ups through the existing task mutations.

`GET /v1/tasks/{taskId}` → `200 OK`. Snapshot fields are read consistently. `canControl` indicates whether the device may control this task. `canRetry` applies to `failed` and `interrupted` with a confirmed empty worker scope, subject to current grants and project configuration. `activeDecision` is null except during an open question. An optional result is present on success. Earlier states can show a reason code and a safe timeline explanation. The artifact list is always present and empty until publication. Task list items and details use the same `networkMode` and `networkNotice` fields. Before launch they can reflect the reported host policy. After Standard launch intent is recorded the warning stays with the task, including after completion or a host policy change. Views omit these fields when no mode is known.

```json
{
  "taskId":"tsk_example","projectId":"proj_example","parentTaskId":null,
  "text":"Make this page easier to read on a phone.","state":"waiting_input",
  "createdAt":"2026-01-01T12:03:00Z","updatedAt":"2026-01-01T12:04:00Z",
  "lastEventSeq":4,"attemptNumber":1,"reasonCode":null,"canControl":true,"canRetry":false,
  "activeDecision":{"decisionId":"dec_example","question":"Which page should I update first?","choices":["Home page","Contact page"]},
  "result":null,"artifacts":[]
}
```

On success, the same shape has `state: "succeeded"`, `activeDecision: null`, a `result` such as the following, and its artifact manifest. `baseCommit` is the full Git object ID of the task baseline. A check lists a name, status (`passed`, `failed`, or `skipped`), and safe plain-text evidence. Required checks must have passed. Manifest fields are artifact ID, display name, exact byte length, media type, lowercase SHA-256 of the bytes, and availability. The digest below is for the five UTF-8 bytes of the example download.

```json
{
  "result":{"summary":"Updated the home page typography.","baseCommit":"3aaf80e85addcd4fd3967d86ffb0356c8a386f063","checks":[{"name":"Mobile layout check","status":"passed","evidence":"The sample layout fits the target viewport."}]},
  "artifacts":[{"artifactId":"art_example","name":"summary.txt","sizeBytes":5,"mediaType":"text/plain","sha256":"2cf24dba5fb0a30e26e83b2ac5b9e29e1b161e5c1fa7425e73043362938b9824","available":true}]
}
```

`GET /v1/tasks/{taskId}/events?after=2&limit=25` → `200 OK`. `after` is the last consumed sequence, default 0. Each task has monotonically increasing sequences starting at 1. Return ascending events strictly above `after`. The next cursor is the highest returned sequence, or the supplied `after` for an empty page. An `after` beyond the current high-water mark is invalid. The phone renders idempotently by sequence and resumes after the last event consumed. A detail's high-water mark provides a consistent starting boundary for watching only new events. For a full timeline start at 0. Use bounded polling with backoff, refresh the detail after new events, and suspend polling off-screen. No long-lived event connection is required.

```json
{
  "items":[
    {"seq":3,"at":"2026-01-01T12:03:02Z","type":"state_changed","data":{"state":"running","attemptNumber":1}},
    {"seq":4,"at":"2026-01-01T12:04:00Z","type":"decision_opened","data":{"state":"waiting_input","decisionId":"dec_example","question":"Which page should I update first?","choices":["Home page","Contact page"]}}
  ],
  "nextCursor":4,"hasMore":false
}
```

Event payloads are allowlisted. `state_changed` records a state and optional attempt number and reason code, including accepted, queued, retry and terminal transitions. `progress` supplies a short plain-text summary. `message_added` supplies the message ID and text. `decision_opened` and `decision_answered` also identify the question and resulting state or transition, with the latter carrying the answer message ID and text. `artifacts_published` or `artifact_removed` carries affected artifact IDs. Cancellation of an open question closes it in the same transaction, with the canceled state in the timeline. The state and all events for a successful mutation become visible together.

`POST /v1/tasks/{taskId}/messages` → `202 Accepted`. Send `kind: "guidance"` with no decision ID, or `kind: "answer"` with the current decision ID. Answers are nonblank text. Listed choices are suggestions. Free-form answers are allowed. A stale or closed question returns `DECISION_STALE`. Guidance is accepted only while the task is queued, running or waiting for an answer. It becomes available at the next launch boundary.

Request

```json
{"requestId":"43ced504-7885-4c8d-ad6b-286be4015d7f","kind":"answer","decisionId":"dec_example","text":"Start with the home page."}
```

Response

```json
{"requestId":"43ced504-7885-4c8d-ad6b-286be4015d7f","taskId":"tsk_example","messageId":"msg_example","state":"queued","eventSeq":5}
```

`POST /v1/tasks/{taskId}/cancel` → `202 Accepted`. Request and example response

```json
{"requestId":"e3dc0d2b-b59c-4e12-9d55-f346c6a227c9"}
```

```json
{"requestId":"e3dc0d2b-b59c-4e12-9d55-f346c6a227c9","taskId":"tsk_example","state":"cancel_requested","eventSeq":7}
```

If no worker scope can still execute, a legal cancel can return `canceled` immediately. A new cancel request for a task already canceling or canceled returns a receipt for that state without adding a second transition. Canceling from `succeeded` or `failed` returns `STATE_CONFLICT`.

`POST /v1/tasks/{taskId}/retry` → `202 Accepted`. Only available from `failed` or `interrupted`, with a confirmed empty worker scope. Retry keeps the task and allocates a fresh attempt. Example for a separate interrupted task

```json
{"requestId":"f55952eb-1a0d-40d7-a4e8-51faf43f7a70"}
```

```json
{"requestId":"f55952eb-1a0d-40d7-a4e8-51faf43f7a70","taskId":"tsk_interrupted","state":"queued","eventSeq":12}
```

## Artifact bytes

`GET /v1/tasks/{taskId}/artifacts/{artifactId}` → `200 OK` with exact bytes. Example response has body `hello`, `Content-Type: text/plain`, `Content-Length: 5`, `Content-Disposition: attachment; filename="summary.txt"`, `X-Content-Type-Options: nosniff` and `Cache-Control: no-store`. Use an encoded filename parameter for international names where appropriate. Downloads can be retried from the beginning. No range support is required. JSON errors retain the normal envelope. A visible, explicitly removed artifact returns `410 ARTIFACT_UNAVAILABLE`.

## Stable errors and reasons

Every structured API error has this shape. Status and code drive behavior. The text is safe for display and can change. A proxy may instead return a generic transport failure.

```json
{"error":{"code":"DECISION_STALE","message":"This question is no longer open."}}
```

| HTTP status | Stable codes | Meaning |
| --- | --- | --- |
| 400 | `INVALID_REQUEST`, `INVALID_CURSOR` | Malformed JSON, missing or invalid data, or a malformed or inapplicable cursor. |
| 401 | `AUTH_REQUIRED` | Missing, expired or revoked session. |
| 403 | `ORIGIN_DENIED`, `CSRF_INVALID`, `FORBIDDEN` | Request origin, CSRF token or visible resource permission failed. |
| 404 | `NOT_FOUND` | Resource absent or outside the caller's visibility. |
| 405 | `METHOD_NOT_ALLOWED` | Route does not support the requested method. |
| 409 | `PAIR_APPROVAL_PENDING`, `IDEMPOTENCY_CONFLICT`, `STATE_CONFLICT`, `DECISION_STALE`, `RETRY_UNSAFE`, `PROJECT_DISABLED` | Wait for the operator, recover the original operation, refresh state, refresh the question, wait for confirmed worker shutdown, or select an active project. |
| 410 | `PAIR_INVALID`, `ARTIFACT_UNAVAILABLE` | Invalid, spent or expired pairing claim, or known removed artifact. |
| 413 | `REQUEST_TOO_LARGE` | Request exceeds the supported bound. |
| 415 | `UNSUPPORTED_MEDIA_TYPE` | Mutation is not JSON. |
| 429 | `RATE_LIMITED` | Request limit exceeded. Honor `Retry-After`. |
| 500 | `INTERNAL_ERROR` | Unexpected server failure. |
| 503 | `INTAKE_UNAVAILABLE`, `CAPACITY_UNAVAILABLE`, `BASELINE_UNAVAILABLE` | Intake unavailable, quota or storage prevents admission, or approved baseline cannot be resolved. Retry unchanged when eligible. Retryable overload includes `Retry-After`. |

Stable asynchronous reason codes for health, state events and task detail are `AGENT_AUTH_REQUIRED`, `AGENT_UNAVAILABLE`, `AGENT_PROTOCOL_ERROR`, `ISOLATION_UNAVAILABLE`, `WORKSPACE_UNAVAILABLE`, `PROJECT_DISABLED`, `CAPACITY_UNAVAILABLE`, `CHECK_FAILED`, `OUTPUT_UNAVAILABLE`, `TIME_LIMIT`, `ROUND_LIMIT`, `RUN_INTERRUPTED` and `TERMINATION_UNCONFIRMED`. Authentication probes expose a boolean/readiness category without identifiers. Provider-specific failures map to the nearest safe reason code with no sensitive diagnostics. Unknown future codes fall back to a generic status.

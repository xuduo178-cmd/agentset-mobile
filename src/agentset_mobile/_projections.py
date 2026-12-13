"""Phone-facing, bounded projections of trusted host state."""

from base64 import urlsafe_b64decode
from collections.abc import Mapping
from dataclasses import dataclass
import hmac
import json
import re
import sqlite3
from struct import pack, unpack

from ._access import (
    DeviceAccess, _OWN_VISIBILITY, _SHARED_VISIBILITY, _SHARE_JOIN, _TASK_CONTROL, b64,
    permission_names,
)
from ._artifacts import ADAPTER_CHECK_NAMES, CHECK_EVIDENCE, CHECK_NAME
from ._results import safe_summary
from .store import Store, StoreError, TaskEvent, _CREATE_ROUTE, _at, _json


_COORDINATOR_STATES = frozenset({"ready", "recovering", "unavailable", "unknown"})
_AGENTS = frozenset({"claude_code", "codex"})
_AGENT_STATES = frozenset({"ready", "needs_login", "unavailable", "unknown"})
_REASONS = frozenset({
    "AGENT_AUTH_REQUIRED", "AGENT_UNAVAILABLE", "AGENT_PROTOCOL_ERROR", "ISOLATION_UNAVAILABLE",
    "WORKSPACE_UNAVAILABLE", "PROJECT_DISABLED", "CAPACITY_UNAVAILABLE", "CHECK_FAILED",
    "OUTPUT_UNAVAILABLE", "TIME_LIMIT", "ROUND_LIMIT", "RUN_INTERRUPTED", "TERMINATION_UNCONFIRMED",
})
_LEGACY_REASONS = {
    "ADAPTER_ERROR": "AGENT_UNAVAILABLE",
    "EXECUTION_POLICY_CHANGED": "AGENT_UNAVAILABLE",
    "EXECUTION_UNAVAILABLE": "AGENT_UNAVAILABLE",
    "EVIDENCE_MISSING": "OUTPUT_UNAVAILABLE",
    "GUIDANCE_NOT_APPLIED": "ROUND_LIMIT",
    "RESULT_INVALID": "AGENT_PROTOCOL_ERROR",
    "RESULT_WITHHELD": "OUTPUT_UNAVAILABLE",
    "SCOPE_STOP_UNCONFIRMED": "TERMINATION_UNCONFIRMED",
    "STORAGE_LIMIT": "CAPACITY_UNAVAILABLE",
    "STORAGE_UNAVAILABLE": "CAPACITY_UNAVAILABLE",
    "WORKSPACE_INVALID": "WORKSPACE_UNAVAILABLE",
}
_EVENT_FIELDS = {
    "state_changed": ("state", "attemptNumber", "reasonCode"),
    "progress": ("summary",),
    "message_added": ("messageId", "text"),
    "decision_opened": ("state", "decisionId", "question", "choices"),
    "decision_answered": ("state", "decisionId", "messageId", "text"),
    "start_deferred": ("reasonCode",),
    "stop_pending": ("reasonCode",),
    "scope_stopped": ("canRetry",),
    "verification": ("name", "outcome"),
    "result": ("summary",),
    "artifacts_published": ("artifactIds",),
    "artifact_removed": ("artifactIds",),
}
_CONVERSATION_TASKS = f"""SELECT t.id, t.creation_seq, t.text, t.state,
    {_TASK_CONTROL} AS can_control
    FROM tasks t {_SHARE_JOIN}
    WHERE t.project_id = :project AND ({_OWN_VISIBILITY} OR {_SHARED_VISIBILITY})"""
_CONVERSATION_PAGE = 50
_STOPPABLE_STATES = frozenset({"queued", "running", "waiting_input", "interrupted"})


def _safe_reason(reason: object) -> str | None:
    if isinstance(reason, str):
        return reason if reason in _REASONS else _LEGACY_REASONS.get(reason)
    return None


def _event(event: TaskEvent) -> dict:
    data = {key: event.data[key] for key in _EVENT_FIELDS.get(event.type, ()) if key in event.data}
    if "reasonCode" in data:
        data["reasonCode"] = _safe_reason(data["reasonCode"])
    if "summary" in data:
        data["summary"] = safe_summary(data["summary"])
    return {"seq": event.seq, "at": event.at, "type": event.type, "data": data}


def _conversation_event(row: sqlite3.Row) -> dict:
    data = json.loads(row["data"])
    task = {"taskId": row["id"], "order": row["creation_seq"]}
    if row["type"] == "state_changed" and data.get("state") == "accepted":
        return {**task, "seq": row["seq"], "at": row["at"], "type": "prompt",
                "data": {"text": row["text"]}}
    event = TaskEvent(row["seq"], row["at"], row["type"], data)
    return {**task, **_event(event)}


def _network_view(mode: object) -> dict:
    if mode == "standard":
        return {"networkMode": "standard", "networkNotice": "Network unrestricted in Standard mode."}
    return {"networkMode": "strict"} if mode == "strict" else {}


def _task_item(connection: sqlite3.Connection, device_id: str, task: sqlite3.Row, agents: dict) -> dict:
    parent_id = task["parent_task_id"]
    if parent_id is not None:
        try:
            DeviceAccess.visible_task(connection, device_id, parent_id)
        except StoreError:
            parent_id = None
    mode = task["network_mode"]
    if task["state"] in ("queued", "waiting_input", "running") and mode != "standard":
        configured = agents.get(task["project_id"], {}).get("networkMode")
        if mode is None or (configured == "standard" and task["state"] != "running"):
            mode = configured
    return {
        "taskId": task["id"], "projectId": task["project_id"], "parentTaskId": parent_id,
        "state": task["state"], "text": task["text"], "createdAt": task["created_at"],
        "updatedAt": task["updated_at"], "lastEventSeq": task["last_event_seq"],
        **_network_view(mode),
    }


def _result(connection: sqlite3.Connection, task: sqlite3.Row) -> dict | None:
    row = Store._result_event(connection, task["id"])
    if row is None:
        return None
    result_data = json.loads(row["data"])
    summary = safe_summary(result_data.get("summary"))
    if summary is None:
        return None
    check = connection.execute(
        """SELECT data FROM task_events WHERE task_id = ? AND seq = ? AND type = 'verification'""",
        (task["id"], row["seq"] - 1),
    ).fetchone()
    checks = []
    review_name = ADAPTER_CHECK_NAMES.get(result_data.get("reviewAgent"))
    if review_name is not None:
        checks.append({
            "name": review_name, "status": "passed", "evidence": "The configured adapter returned a review report.",
        })
    if check is not None and json.loads(check["data"]) == {"name": CHECK_NAME, "outcome": "passed"}:
        checks.append({
            "name": CHECK_NAME, "status": "passed", "evidence": CHECK_EVIDENCE,
        })
    return {"summary": summary, "baseCommit": task["base_commit"], "checks": checks}


def _task_reason(connection: sqlite3.Connection, task: sqlite3.Row) -> str | None:
    latest = connection.execute(
        """SELECT seq, data FROM task_events WHERE task_id = ?
        AND type IN ('state_changed', 'decision_opened', 'decision_answered', 'stop_pending')
        ORDER BY seq DESC LIMIT 1""",
        (task["id"],),
    ).fetchone()
    if latest is None:
        return None
    reason = _safe_reason(json.loads(latest["data"]).get("reasonCode"))
    if reason is None and task["state"] == "queued":
        # Slice 3 queued a postponed round immediately after its readiness event.
        deferred = connection.execute(
            "SELECT data FROM task_events WHERE task_id = ? AND seq = ? AND type = 'start_deferred'",
            (task["id"], latest["seq"] - 1),
        ).fetchone()
        if deferred:
            reason = _safe_reason(json.loads(deferred["data"]).get("reasonCode"))
    return reason


@dataclass(frozen=True)
class AgentReadiness:
    agent: str
    state: str
    reason: str | None = None
    network_mode: str | None = None


class Projections:
    def __init__(self, access: DeviceAccess, *, readiness_seconds: int = 60):
        self.access = access
        self.store = access.store
        self._readiness_ms = readiness_seconds * 1000

    def record_readiness(
        self, coordinator: str, agents: Mapping[str, AgentReadiness],
    ) -> None:
        """Publish a completed host-side probe as one snapshot."""
        if coordinator not in _COORDINATOR_STATES:
            raise ValueError("Invalid coordinator readiness.")
        values = {}
        with self.store._transaction(write=True) as connection:
            configured = {
                row[0] for row in connection.execute("SELECT id FROM projects")
            }
            for project_id, probe in agents.items():
                if (project_id not in configured or probe.agent not in _AGENTS
                        or probe.state not in _AGENT_STATES
                        or probe.network_mode not in (None, "strict", "standard")
                        or (probe.reason is not None and probe.reason not in _REASONS)):
                    raise ValueError("Invalid project readiness.")
                values[project_id] = {
                    "agent": probe.agent, "agentState": probe.state, "reasonCode": probe.reason,
                    **_network_view(probe.network_mode),
                }
            connection.execute(
                """UPDATE private_api SET checked_at_ms = ?, coordinator = ?, agent_readiness = ?
                WHERE singleton = 1""",
                (self.store._utc_ms(), coordinator, _json(values)),
            )

    def set_intake(self, enabled: bool) -> None:
        with self.store._transaction(write=True) as connection:
            connection.execute("UPDATE private_api SET intake_enabled = ? WHERE singleton = 1",
                               (enabled,))

    @staticmethod
    def check_intake(connection: sqlite3.Connection) -> None:
        if not connection.execute(
            "SELECT intake_enabled FROM private_api WHERE singleton = 1"
        ).fetchone()[0]:
            raise StoreError("INTAKE_UNAVAILABLE")

    @staticmethod
    def projects(connection: sqlite3.Connection, device_id: str) -> list[dict]:
        rows = connection.execute(
            """SELECT p.id, p.enabled, v.config, v.initial_adapter, g.permissions FROM device_grants g
            JOIN projects p ON p.id = g.project_id
            JOIN project_versions v ON v.project_id = p.id AND v.generation = p.generation
            WHERE g.device_id = ? AND g.permissions != 0 ORDER BY p.id""",
            (device_id,),
        )
        return [{
            "id": row["id"], "name": json.loads(row["config"])["name"],
            "enabled": bool(row["enabled"]), "defaultAgent": row["initial_adapter"],
            "permissions": permission_names(row["permissions"]),
        } for row in rows]

    def health(self, connection: sqlite3.Connection, device_id: str) -> dict:
        status = connection.execute(
            """SELECT intake_enabled, checked_at_ms, coordinator, agent_readiness
            FROM private_api WHERE singleton = 1"""
        ).fetchone()
        checked = status["checked_at_ms"]
        fresh = checked is not None and 0 <= self.store._utc_ms() - checked < self._readiness_ms
        cached = json.loads(status["agent_readiness"])
        projects = []
        for project in self.projects(connection, device_id):
            project_id, agent = project["id"], project["defaultAgent"]
            probe = cached.get(project_id, {})
            network = _network_view(probe.get("networkMode")) if probe.get("agent") == agent else {}
            if not fresh or probe.get("agent") != agent:
                probe = {"agent": agent, "agentState": "unknown", "reasonCode": None}
            projects.append({"projectId": project_id, **probe, **network})
        return {
            "canAccept": bool(status["intake_enabled"]) and self.store._has_capacity(connection),
            "coordinator": status["coordinator"] if fresh else "unknown",
            "checkedAt": _at(checked) if checked is not None else None,
            "projects": projects,
        }

    def tasks(
        self, connection: sqlite3.Connection, device_id: str, *,
        project_id: str | None, cursor: str | None, limit: int,
    ) -> dict:
        scope = _json([device_id, "/v1/tasks", project_id]).encode("utf-8")
        parameters = {"device": device_id, "project": project_id, "limit": limit + 1}
        conditions = []
        if cursor is None:
            parameters["revision"] = connection.execute(
                "SELECT visibility_revision FROM private_api WHERE singleton = 1"
            ).fetchone()[0]
        else:
            parameters["before"], parameters["revision"] = self._read_cursor(scope, cursor)
            conditions.append("t.creation_seq < :before")
        if project_id is not None:
            self.access.project_permissions(connection, device_id, project_id)
            conditions.append("t.project_id = :project")
        conditions.append(f"""(
            ({_OWN_VISIBILITY} AND g.own_since <= :revision) OR
            ({_SHARED_VISIBILITY} AND g.shared_since <= :revision AND s.visible_since <= :revision)
        )""")
        where = " AND ".join(conditions)
        rows = connection.execute(
            f"""SELECT t.* FROM tasks t {_SHARE_JOIN}
            WHERE {where} ORDER BY t.creation_seq DESC LIMIT :limit""",
            parameters,
        ).fetchall()
        more = len(rows) > limit
        rows = rows[:limit]
        next_cursor = None
        if more:
            payload = pack(">QQ", rows[-1]["creation_seq"], parameters["revision"])
            signature = self.access._sign(b"task-cursor", payload + scope)
            next_cursor = b64(payload + signature).decode("ascii")
        agents = self._configured_agents(connection)
        return {
            "items": [_task_item(connection, device_id, row, agents) for row in rows],
            "nextCursor": next_cursor, "hasMore": more,
        }

    def _read_cursor(self, scope: bytes, cursor: str) -> tuple[int, int]:
        if not re.fullmatch(r"[A-Za-z0-9_-]{64}", cursor):
            raise StoreError("INVALID_CURSOR")
        decoded = urlsafe_b64decode(cursor)
        payload, signature = decoded[:16], decoded[16:]
        if not hmac.compare_digest(signature, self.access._sign(b"task-cursor", payload + scope)):
            raise StoreError("INVALID_CURSOR")
        return unpack(">QQ", payload)

    def conversation(
        self, connection: sqlite3.Connection, device_id: str, *, project_id: str, cursor: str | None,
    ) -> dict:
        self.access.project_permissions(connection, device_id, project_id)
        scope = _json([device_id, project_id]).encode("utf-8")
        parameters = {"device": device_id, "project": project_id, "limit": _CONVERSATION_PAGE + 1}
        before = ""
        if cursor is not None:
            parameters["at"], parameters["order"], parameters["seq"] = self._conversation_position(scope, cursor)
            before = "AND (e.at, t.creation_seq, e.seq) < (:at, :order, :seq)"
        rows = connection.execute(
            f"""WITH visible AS ({_CONVERSATION_TASKS})
            SELECT t.*, e.seq, e.at, e.type, e.data, d.id AS open_decision
            FROM visible t JOIN task_events e ON e.task_id = t.id
            LEFT JOIN task_decisions d ON d.task_id = t.id AND d.closed_at IS NULL
                AND t.state = 'waiting_input' AND t.can_control
            WHERE (e.type IN ('progress', 'message_added', 'decision_opened', 'decision_answered',
                              'result', 'start_deferred')
                OR (e.type = 'state_changed' AND json_extract(e.data, '$.state')
                    IN ('accepted', 'failed', 'canceled', 'interrupted')))
                {before}
            ORDER BY e.at DESC, t.creation_seq DESC, e.seq DESC LIMIT :limit""",
            parameters,
        ).fetchall()
        rows, more = rows[:_CONVERSATION_PAGE], len(rows) > _CONVERSATION_PAGE
        items = [_conversation_event(row) for row in rows]
        questions = {}
        stoppable = {}
        latest_task = None
        # Reconcile optimistic local bubbles even if the mutation response was lost.
        # Other devices' operation IDs are never part of a shared conversation.
        sent_tasks = {item["taskId"] for item in items
                      if item["type"] in ("prompt", "message_added", "decision_answered")}
        operations = {}
        if sent_tasks:
            placeholders = ", ".join("?" for _ in sent_tasks)
            operations = {
                (row["task_id"], row["seq"]): row["request_id"]
                for row in connection.execute(
                    f"""SELECT task_id, request_id,
                    CASE WHEN route = ? THEN 0 ELSE json_extract(receipt, '$.event_seq') END AS seq
                    FROM operation_receipts WHERE device_id = ? AND task_id IN ({placeholders})
                    AND (route = ? OR route LIKE '%/messages')""",
                    (_CREATE_ROUTE, device_id, *sent_tasks, _CREATE_ROUTE),
                )
            }
        for row, item in zip(rows, items, strict=True):
            if row["can_control"] and row["state"] in _STOPPABLE_STATES:
                stoppable[row["id"]] = {"id": row["id"], "text": row["text"][:36], "state": row["state"]}
            if (item["type"] == "decision_opened" and row["open_decision"]
                    and item["data"].get("decisionId") == row["open_decision"]):
                questions[(row["id"], row["seq"])] = item
            position = (item["taskId"], 0 if item["type"] == "prompt" else item["seq"])
            if position in operations:
                item["requestId"] = operations[position]
            if item["type"] == "result":
                item["downloads"] = [{
                    "artifactId": row["id"], "name": row["name"],
                } for row in connection.execute(
                    """SELECT id, name FROM artifacts
                    WHERE task_id = ? AND published = 1 AND payload IS NOT NULL ORDER BY ordinal""",
                    (item["taskId"],),
                )]
        next_cursor = None
        if more:
            last = rows[-1]
            payload = _json([last["at"], last["creation_seq"], last["seq"]]).encode("utf-8")
            next_cursor = b64(payload + self.access._sign(b"conversation-cursor", payload + scope)).decode("ascii")
        if cursor is None:
            # Context follows the newest visible task even when its older
            # events are outside this page. Read-only tasks cannot take notes.
            recent = connection.execute(
                f"""WITH visible AS ({_CONVERSATION_TASKS})
                SELECT id, state, can_control FROM visible ORDER BY creation_seq DESC LIMIT 1""",
                parameters,
            ).fetchone()
            if recent is not None:
                latest_task = {"id": recent["id"], "state": recent["state"],
                               "canControl": bool(recent["can_control"])}
            # Keep the newest actionable question reachable even when it is older
            # than the opening page. Earlier pages carry their own open questions.
            latest = connection.execute(
                f"""WITH visible AS ({_CONVERSATION_TASKS})
                SELECT t.*, e.seq, e.at, e.type, e.data
                FROM visible t JOIN task_decisions d ON d.task_id = t.id AND d.closed_at IS NULL
                JOIN task_events e ON e.task_id = t.id AND e.type = 'decision_opened'
                    AND json_extract(e.data, '$.decisionId') = d.id
                WHERE t.state = 'waiting_input' AND t.can_control
                ORDER BY e.at DESC, t.creation_seq DESC, e.seq DESC LIMIT 1""", parameters,
            ).fetchone()
            if latest is not None:
                key = (latest["id"], latest["seq"])
                if key not in questions:
                    questions[key] = _conversation_event(latest)
                stoppable[latest["id"]] = {
                    "id": latest["id"], "text": latest["text"][:36], "state": latest["state"],
                }
        return {"deviceId": device_id, "items": items, "nextCursor": next_cursor,
                "questions": list(questions.values()), "stoppable": list(stoppable.values()),
                "latestTask": latest_task}

    def _conversation_position(self, scope: bytes, cursor: str) -> tuple[str, int, int]:
        if not re.fullmatch(r"[A-Za-z0-9_-]{60,160}", cursor):
            raise StoreError("INVALID_CURSOR")
        try:
            decoded = urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4))
        except ValueError as error:
            raise StoreError("INVALID_CURSOR") from error
        payload, signature = decoded[:-32], decoded[-32:]
        if not hmac.compare_digest(signature, self.access._sign(b"conversation-cursor", payload + scope)):
            raise StoreError("INVALID_CURSOR")
        return tuple(json.loads(payload))

    def task(self, connection: sqlite3.Connection, device_id: str, task_id: str) -> dict:
        task = self.access.visible_task(connection, device_id, task_id)
        decision = self.store._open_decision_for(connection, task_id)
        can_retry = bool(task["can_control"])
        if can_retry:
            try:
                self.store._check_retry(connection, task)
            except StoreError:
                can_retry = False
        return {
            **_task_item(connection, device_id, task, self._configured_agents(connection)),
            "attemptNumber": self.store._attempt_number(connection, task_id),
            "reasonCode": _task_reason(connection, task),
            "canControl": bool(task["can_control"]),
            "canRetry": can_retry,
            "activeDecision": {
                "decisionId": decision.id, "question": decision.question, "choices": decision.choices,
            } if decision else None,
            "result": _result(connection, task) if task["state"] == "succeeded" else None,
            "artifacts": [{
                "artifactId": row["id"], "name": row["name"], "sizeBytes": row["size_bytes"],
                "mediaType": row["media_type"], "sha256": row["sha256"],
                "available": bool(row["available"]),
            } for row in connection.execute(
                """SELECT id, name, size_bytes, media_type, sha256, payload IS NOT NULL AS available
                FROM artifacts WHERE task_id = ? AND published = 1 ORDER BY ordinal""",
                (task_id,),
            )],
        }

    @staticmethod
    def _configured_agents(connection: sqlite3.Connection) -> dict:
        return json.loads(connection.execute(
            "SELECT agent_readiness FROM private_api WHERE singleton = 1",
        ).fetchone()[0])

    def events(
        self, connection: sqlite3.Connection, device_id: str, task_id: str, *, after: int, limit: int,
    ) -> dict:
        task = self.access.visible_task(connection, device_id, task_id)
        page = self.store._event_page(connection, task_id, task["last_event_seq"], after, limit)
        return {
            "items": [_event(event) for event in page.items],
            "nextCursor": page.next_cursor, "hasMore": page.has_more,
        }

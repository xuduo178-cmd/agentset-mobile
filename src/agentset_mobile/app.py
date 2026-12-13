"""The loopback ASGI service and its private phone API."""

import asyncio
from contextlib import contextmanager
from dataclasses import dataclass
from email.utils import formatdate
import hmac
import json
import logging
from math import ceil
import re
import sqlite3
from threading import Lock
import time
from urllib.parse import parse_qsl, quote, urlsplit

from ._access import CREATE, DeviceAccess, credential_digest
from ._phone import is_shell, send_shell
from ._projections import Projections
from .store import BaselineUnavailable, Store, StoreError, _at, _validate_text


_COOKIE = b"__Host-agentset_session"
_LOG = logging.getLogger(__name__)
_COOKIE_FLAGS = b"; Path=/; Secure; HttpOnly; SameSite=Strict"
_CLEAR_COOKIE = _COOKIE + b"=; Max-Age=0; Expires=Thu, 01 Jan 1970 00:00:00 GMT" + _COOKIE_FLAGS
_TASK_PATH = re.compile(r"/v1/tasks/([^/]+)(?:/(events|messages|cancel|retry)|/artifacts/([^/]+))?")
_DOWNLOAD_CHUNK = 64 * 1024
_JSON_TYPE = re.compile(rb'application/json(?:[ \t]*;[ \t]*charset[ \t]*=[ \t]*(?:utf-8|"utf-8"))?',
                        re.IGNORECASE)
_ROUTES = {
    "/v1/pair": {"POST": "pair"},
    "/v1/pair/complete": {"POST": "complete"},
    "/v1/session": {"GET": "session"},
    "/v1/logout": {"POST": "logout"},
    "/v1/health": {"GET": "health"},
    "/v1/projects": {"GET": "projects"},
    "/v1/conversation": {"GET": "conversation"},
    "/v1/tasks": {"GET": "tasks", "POST": "create"},
}
_ERRORS = {
    "INVALID_REQUEST": (400, "The request is invalid."),
    "INVALID_CURSOR": (400, "This cursor does not apply."),
    "AUTH_REQUIRED": (401, "Pair this device or renew its session."),
    "ORIGIN_DENIED": (403, "This request origin is not allowed."),
    "CSRF_INVALID": (403, "Refresh your session and try again."),
    "FORBIDDEN": (403, "This device does not have permission."),
    "NOT_FOUND": (404, "The requested resource was not found."),
    "METHOD_NOT_ALLOWED": (405, "This method is not supported."),
    "PAIR_APPROVAL_PENDING": (409, "Waiting for local approval."),
    "IDEMPOTENCY_CONFLICT": (409, "This request ID was already used for a different operation."),
    "STATE_CONFLICT": (409, "The task state does not allow this operation."),
    "DECISION_STALE": (409, "This question is no longer open."),
    "RETRY_UNSAFE": (409, "Wait for confirmed worker shutdown."),
    "PROJECT_DISABLED": (409, "This project is disabled."),
    "PAIR_INVALID": (410, "This pairing claim is invalid or has expired."),
    "ARTIFACT_UNAVAILABLE": (410, "This attachment has been removed."),
    "REQUEST_TOO_LARGE": (413, "The request exceeds the supported size."),
    "UNSUPPORTED_MEDIA_TYPE": (415, "Send the request as UTF-8 JSON."),
    "RATE_LIMITED": (429, "Too many requests. Try again shortly."),
    "INTERNAL_ERROR": (500, "The service could not complete the request."),
    "INTAKE_UNAVAILABLE": (503, "Task intake is temporarily unavailable."),
    "CAPACITY_UNAVAILABLE": (503, "The host cannot accept this operation right now."),
    "BASELINE_UNAVAILABLE": (503, "The approved project baseline is unavailable."),
}


@dataclass(frozen=True)
class Limits:
    body_bytes: int = 64 * 1024
    body_seconds: float = 5
    inflight: int = 32
    admissions: int = 4
    pairing_per_minute: int = 30
    reads_per_minute: int = 120
    mutations_per_minute: int = 60

    def __post_init__(self):
        if (not 1 <= self.body_bytes <= 64 * 1024 or not 0 < self.body_seconds <= 5
                or not 1 <= self.admissions <= self.inflight <= 32
                or not 1 <= self.pairing_per_minute <= 30
                or not 1 <= self.reads_per_minute <= 120
                or not 1 <= self.mutations_per_minute <= 60):
            raise ValueError("HTTP limits must be positive and within v1 bounds.")


@dataclass(frozen=True)
class Response:
    status: int
    body: dict | None
    headers: tuple[tuple[bytes, bytes], ...] = ()


@dataclass(frozen=True)
class Download:
    task_id: str
    artifact_id: str
    session_digest: bytes
    name: str
    media_type: str
    size: int


class RequestError(StoreError):
    def __init__(self, code: str, *headers: tuple[bytes, bytes]):
        super().__init__(code)
        self.headers = headers


class Disconnected(Exception):
    pass


class RequestBudget:
    """In-process limits for one loopback HTTP server."""

    def __init__(self, limits: Limits, *, clock=time.monotonic):
        self.limits = limits
        self.clock = clock
        self.lock = Lock()
        self.inflight = 0
        self.admissions = 0
        self.window = -1
        self.counts = {}

    def enter(self) -> None:
        with self.lock:
            if self.inflight >= self.limits.inflight:
                raise RequestError("RATE_LIMITED", (b"retry-after", b"1"))
            self.inflight += 1

    def leave(self) -> None:
        with self.lock:
            self.inflight -= 1

    @contextmanager
    def admit(self):
        with self.lock:
            if self.admissions >= self.limits.admissions:
                raise RequestError("RATE_LIMITED", (b"retry-after", b"1"))
            self.admissions += 1
        try:
            yield
        finally:
            with self.lock:
                self.admissions -= 1

    def spend(self, key: tuple[str, ...], limit: int) -> None:
        with self.lock:
            now = self.clock()
            window = int(now // 60)
            if window != self.window:
                self.window = window
                self.counts.clear()
            count = self.counts.get(key, 0)
            if count >= limit:
                retry_after = ceil((window + 1) * 60 - now)
                raise RequestError("RATE_LIMITED", (b"retry-after", str(retry_after).encode("ascii")))
            self.counts[key] = count + 1


def _error(error: StoreError) -> Response:
    code = error.code if error.code in _ERRORS else "INTERNAL_ERROR"
    status, message = _ERRORS[code]
    headers = getattr(error, "headers", ())
    if code == "PAIR_APPROVAL_PENDING":
        headers += ((b"retry-after", b"2"),)
    elif status == 503:
        headers += ((b"retry-after", b"5"),)
    return Response(status, {"error": {"code": code, "message": message}}, headers)


def _headers(*, attachment: bool = False) -> list[tuple[bytes, bytes]]:
    policy = b"default-src 'none'; frame-ancestors 'none'"
    if attachment:
        policy += b"; sandbox"
    return [
        (b"cache-control", b"no-store"),
        (b"x-content-type-options", b"nosniff"),
        (b"content-security-policy", policy),
        (b"referrer-policy", b"no-referrer"),
    ]


async def _send(send, response: Response) -> None:
    headers = [*_headers(), *response.headers]
    body = b""
    if response.body is not None:
        body = json.dumps(response.body, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        headers.extend([
            (b"content-type", b"application/json"), (b"content-length", str(len(body)).encode("ascii")),
        ])
    await send({"type": "http.response.start", "status": response.status, "headers": headers})
    await send({"type": "http.response.body", "body": body})


def _route(path: str) -> tuple[dict[str, str], str | None, str | None]:
    routes = _ROUTES.get(path)
    if routes is not None:
        return routes, None, None
    match = _TASK_PATH.fullmatch(path)
    if match is None:
        raise StoreError("NOT_FOUND")
    task_id, action, artifact_id = match.groups()
    if artifact_id is not None:
        return {"GET": "artifact"}, task_id, artifact_id
    if action in (None, "events"):
        return {"GET": action or "task"}, task_id, None
    return {"POST": action}, task_id, None


def _header(headers: list, name: bytes) -> bytes | None:
    values = [value for key, value in headers if key == name]
    if len(values) > 1:
        raise StoreError("ORIGIN_DENIED" if name in (b"host", b"origin") else "INVALID_REQUEST")
    return values[0] if values else None


def _session_cookie(headers: list) -> bytes | None:
    values = []
    for name, value in headers:
        if name == b"cookie":
            for field in value.split(b";"):
                key, separator, token = field.strip().partition(b"=")
                if separator and key == _COOKIE:
                    values.append(token)
    return values[0] if len(values) == 1 else None


def _unique_fields(pairs: list[tuple[str, object]]) -> dict:
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate JSON key.")
        result[key] = value
    return result


def _invalid_constant(value: str):
    raise ValueError("Invalid JSON constant.")


async def _read_json(receive, headers: list, limits: Limits) -> dict:
    content_type = _header(headers, b"content-type")
    if content_type is None or not _JSON_TYPE.fullmatch(content_type.strip()):
        raise StoreError("UNSUPPORTED_MEDIA_TYPE")
    length = _header(headers, b"content-length")
    expected = None
    if length is not None:
        if not length.isdigit():
            raise StoreError("INVALID_REQUEST")
        digits = length.lstrip(b"0") or b"0"
        if len(digits) > len(str(limits.body_bytes)) or int(digits) > limits.body_bytes:
            raise StoreError("REQUEST_TOO_LARGE")
        expected = int(digits)
    body = bytearray()
    try:
        async with asyncio.timeout(limits.body_seconds):
            while True:
                chunk = await receive()
                if chunk["type"] == "http.disconnect":
                    raise Disconnected
                fragment = chunk.get("body", b"")
                if len(body) + len(fragment) > limits.body_bytes:
                    raise StoreError("REQUEST_TOO_LARGE")
                body.extend(fragment)
                if not chunk.get("more_body", False):
                    break
    except TimeoutError:
        raise RequestError("INVALID_REQUEST", (b"connection", b"close")) from None
    if expected is not None and len(body) != expected:
        raise StoreError("INVALID_REQUEST")
    try:
        parsed = json.loads(body.decode("utf-8"), object_pairs_hook=_unique_fields,
                            parse_constant=_invalid_constant)
    except (ValueError, RecursionError):
        raise StoreError("INVALID_REQUEST") from None
    if not isinstance(parsed, dict):
        raise StoreError("INVALID_REQUEST")
    return parsed


def _fields(body: dict, required: str = "", optional: str = "") -> None:
    fields = set(required.split())
    if not fields <= body.keys() <= fields | set(optional.split()):
        raise StoreError("INVALID_REQUEST")


def _id_field(value: object, *, optional: bool = False) -> str | None:
    if optional and value is None:
        return None
    _validate_text(value, 256)
    return value


def _query(raw: bytes, names: tuple[str, ...]) -> dict[str, str]:
    if not raw:
        return {}
    if not names or re.search(rb"%(?![0-9A-Fa-f]{2})", raw):
        raise StoreError("INVALID_REQUEST")
    try:
        pairs = parse_qsl(raw.decode("ascii"), keep_blank_values=True, strict_parsing=True,
                          errors="strict", max_num_fields=len(names))
    except ValueError:
        raise StoreError("INVALID_REQUEST") from None
    params = dict(pairs)
    if len(params) != len(pairs) or params.keys() - set(names):
        raise StoreError("INVALID_REQUEST")
    return params


def _query_int(
    params: dict, name: str, default: int, minimum: int, maximum: int, error: str,
) -> int:
    value = params.get(name, str(default))
    if not re.fullmatch(r"[0-9]{1,16}", value) or not minimum <= int(value) <= maximum:
        raise StoreError(error)
    return int(value)


def _origin_host(origin: str) -> bytes:
    try:
        url = urlsplit(origin)
        port = url.port
    except ValueError:
        raise ValueError("Expected an HTTPS origin with no path.") from None
    host = url.netloc
    if (origin != f"https://{host}" or host != host.lower() or port in (0, 443)
            or not re.fullmatch(r"(?:[a-z0-9.-]+|\[[0-9a-f:.]+\])(?::[1-9][0-9]{0,4})?", host)):
        raise ValueError("Expected a canonical HTTPS origin with no path.")
    return host.encode("ascii")


class PrivateAPI:
    def __init__(
        self, store: Store, *, origin: str, host_label: str = "Agentset Mobile",
        limits: Limits | None = None, invite_seconds: int = 600, session_seconds: int = 604800,
        readiness_seconds: int = 60,
    ):
        _validate_text(host_label, 256)
        if not 0 < readiness_seconds <= 60:
            raise ValueError("Readiness lifetime must be positive and at most one minute.")
        self.store = store
        self.host_label = host_label
        self.host = _origin_host(origin)
        self.origin = origin.encode("ascii")
        self.access = DeviceAccess(store, invite_seconds=invite_seconds, session_seconds=session_seconds)
        self.projections = Projections(self.access, readiness_seconds=readiness_seconds)
        self.limits = limits if limits is not None else Limits()
        self.budget = RequestBudget(self.limits)

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            raise RuntimeError("Only HTTP is supported")
        if scope["path"] == "/healthz":
            await app(scope, receive, send)
            return
        try:
            self.budget.enter()
        except StoreError as error:
            await _send(send, _error(error))
            return
        try:
            await self._serve(scope, receive, send)
        finally:
            self.budget.leave()

    async def _serve(self, scope, receive, send):
        try:
            response = await self._request(scope, receive)
        except Disconnected:
            return
        except StoreError as error:
            response = _error(error)
        except BaselineUnavailable:
            response = _error(StoreError("BASELINE_UNAVAILABLE"))
        except sqlite3.Error as error:
            transient = (getattr(error, "sqlite_errorcode", 0) & 255) in (
                sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED, sqlite3.SQLITE_FULL, sqlite3.SQLITE_IOERR,
                sqlite3.SQLITE_READONLY,
            )
            response = _error(StoreError("CAPACITY_UNAVAILABLE" if transient else "INTERNAL_ERROR"))
            if not transient:
                _LOG.error("Private API database operation failed.")
        except Exception:
            _LOG.error("Private API request failed.")
            response = _error(StoreError("INTERNAL_ERROR"))
        if response is None:
            await send_shell(send, scope["path"], head=scope["method"] == "HEAD")
        elif isinstance(response, Download):
            await self._send_attachment(send, response)
        else:
            await _send(send, response)

    async def _request(self, scope, receive) -> Response | Download | None:
        path, raw_query = scope["path"], scope["query_string"]
        headers, method = scope["headers"], scope["method"]
        if (len(scope.get("raw_path") or path.encode("utf-8")) + len(raw_query) > 2048
                or len(headers) > 100
                or sum(len(key) + len(value) for key, value in headers) > 16 * 1024):
            raise StoreError("REQUEST_TOO_LARGE")
        host, origin = _header(headers, b"host"), _header(headers, b"origin")
        if (host is None or host.lower() != self.host
                or (origin is not None or method == "POST") and origin != self.origin):
            raise StoreError("ORIGIN_DENIED")
        if is_shell(path) and method in ("GET", "HEAD") and not raw_query:
            return None
        routes, task_id, artifact_id = _route(path)
        action = routes.get(method)
        if action is None:
            allow = ", ".join(routes).encode("ascii")
            raise RequestError("METHOD_NOT_ALLOWED", (b"allow", allow))
        query_names = {
            "tasks": ("projectId", "cursor", "limit"),
            "conversation": ("projectId", "cursor"),
            "events": ("after", "limit"),
        }
        query = _query(raw_query, query_names.get(action, ()))
        if action in ("pair", "complete"):
            self.budget.spend((action,), self.limits.pairing_per_minute)
        if method == "POST":
            body = await _read_json(receive, headers, self.limits)
            return await asyncio.to_thread(self._post, action, task_id, headers, body)
        return await asyncio.to_thread(self._get, action, task_id, headers, query, artifact_id)

    def _get(
        self, action: str, task_id: str | None, headers: list, query: dict, artifact_id: str | None,
    ) -> Response | Download:
        token = _session_cookie(headers)
        digest = credential_digest(token)
        with self.store._transaction() as connection:
            session = self.access.authenticate(connection, digest)
            device = session.device_id
            self.budget.spend(("read", device), self.limits.reads_per_minute)
            match action:
                case "session":
                    data = {
                        "hostId": self.store.host_id, "hostLabel": self.host_label,
                        "deviceId": device, "deviceLabel": session.label,
                        "expiresAt": _at(session.expires_ms),
                        "csrfToken": self.access.csrf_token(token).decode("ascii"),
                    }
                case "projects":
                    data = {"items": self.projections.projects(connection, device)}
                case "health":
                    data = self.projections.health(connection, device)
                case "tasks":
                    data = self.projections.tasks(
                        connection, device, project_id=_id_field(query.get("projectId"), optional=True),
                        cursor=query.get("cursor"),
                        limit=_query_int(query, "limit", 25, 1, 100, "INVALID_REQUEST"),
                    )
                case "conversation":
                    data = self.projections.conversation(
                        connection, device, project_id=_id_field(query.get("projectId")),
                        cursor=query.get("cursor"),
                    )
                case "task":
                    data = self.projections.task(connection, device, task_id)
                case "events":
                    data = self.projections.events(
                        connection, device, task_id,
                        after=_query_int(query, "after", 0, 0, 2**53 - 1, "INVALID_CURSOR"),
                        limit=_query_int(query, "limit", 25, 1, 100, "INVALID_REQUEST"),
                    )
                case "artifact":
                    row = self._artifact_row(connection, device, task_id, artifact_id)
                    data = Download(
                        task_id, artifact_id, digest, row["name"], row["media_type"], row["size_bytes"],
                    )
        if not session.confirmed:
            self.access.confirm(digest)
        return data if isinstance(data, Download) else Response(200, data)

    def _artifact_row(self, connection, device: str, task_id: str, artifact_id: str) -> sqlite3.Row:
        self.access.visible_task(connection, device, task_id)
        row = connection.execute(
            """SELECT rowid, name, media_type, size_bytes, payload IS NOT NULL AS available
            FROM artifacts WHERE task_id = ? AND id = ? AND published = 1""",
            (task_id, artifact_id),
        ).fetchone()
        if row is None:
            raise StoreError("NOT_FOUND")
        if not row["available"]:
            raise StoreError("ARTIFACT_UNAVAILABLE")
        return row

    @staticmethod
    def _read_artifact(connection, row: sqlite3.Row, offset: int) -> bytes:
        with connection.blobopen("artifacts", "payload", row["rowid"], readonly=True) as blob:
            blob.seek(offset)
            return blob.read(_DOWNLOAD_CHUNK)

    def _continue_download(self, download: Download, offset: int) -> bytes:
        with self.store._transaction() as connection:
            session = self.access.authenticate(connection, download.session_digest)
            row = self._artifact_row(connection, session.device_id, download.task_id, download.artifact_id)
            return self._read_artifact(connection, row, offset)

    async def _send_attachment(self, send, download: Download) -> None:
        fallback = re.sub(r"[^a-zA-Z0-9._ -]", "_", download.name)
        disposition = f'attachment; filename="{fallback}"'
        if fallback != download.name:
            disposition += f"; filename*=UTF-8''{quote(download.name, safe='')}"
        headers = [
            *_headers(attachment=True),
            (b"content-type", download.media_type.encode("ascii")),
            (b"content-length", str(download.size).encode("ascii")),
            (b"content-disposition", disposition.encode("ascii")),
        ]
        try:
            async with asyncio.timeout(30):
                await asyncio.wait_for(send({
                    "type": "http.response.start", "status": 200, "headers": headers,
                }), timeout=1)
                offset = 0
                while True:
                    chunk = await asyncio.to_thread(self._continue_download, download, offset)
                    offset += len(chunk)
                    more = offset < download.size
                    await asyncio.wait_for(send({
                        "type": "http.response.body", "body": chunk, "more_body": more,
                    }), timeout=1)
                    if not more:
                        return
        except (OSError, StoreError, sqlite3.Error):
            # The attachment headers may already be out. End the partial transfer
            # without claiming that the announced length was delivered.
            return

    def _post(self, action: str, task_id: str | None, headers: list, body: dict) -> Response:
        if action == "pair":
            _fields(body, "invite pairingId proof deviceLabel")
            return Response(202, self.access.pair(
                body["invite"], body["pairingId"], body["proof"], body["deviceLabel"],
            ))
        if action == "complete":
            _fields(body, "pairingId proof")
            token, session = self.access.complete(body["pairingId"], body["proof"])
            expires = formatdate(session.expires_ms // 1000, usegmt=True).encode("ascii")
            cookie = _COOKIE + b"=" + token + b"; Expires=" + expires + _COOKIE_FLAGS
            return Response(200, {"status": "paired", "deviceId": session.device_id},
                            ((b"set-cookie", cookie),))

        token = _session_cookie(headers)
        digest = credential_digest(token)

        def check_csrf():
            supplied = [value for name, value in headers if name == b"x-csrf-token"]
            if len(supplied) != 1 or not hmac.compare_digest(supplied[0], self.access.csrf_token(token)):
                raise StoreError("CSRF_INVALID")

        if action == "logout":
            _fields(body)
            self.access.logout(digest, check_csrf)
            return Response(204, None, ((b"set-cookie", _CLEAR_COOKIE),))
        with self.store._transaction() as connection:
            device = self.access.authenticate(connection, digest).device_id
            check_csrf()
            self.budget.spend(("mutation", device), self.limits.mutations_per_minute)
        if action == "create":
            with self.budget.admit():
                return self._create(device, digest, body)
        return self._control(action, device, digest, task_id, body)

    def _create(self, device: str, digest: bytes, body: dict) -> Response:
        _fields(body, "requestId projectId text", "parentTaskId")

        def authorize(connection, device_id, project_id, parent_id):
            self.access.authenticate(connection, digest)
            if not self.access.project_permissions(connection, device_id, project_id) & CREATE:
                raise StoreError("FORBIDDEN")
            if parent_id is not None:
                parent = self.access.visible_task(connection, device_id, parent_id)
                if parent["project_id"] != project_id:
                    raise StoreError("NOT_FOUND")

        receipt = self.store.admit_task(
            device_id=device, request_id=body["requestId"],
            project_id=_id_field(body["projectId"]), text=body["text"],
            parent_task_id=_id_field(body.get("parentTaskId"), optional=True),
            authorize=authorize, check_intake=self.projections.check_intake,
        )
        return Response(receipt.status_code, {
            "requestId": receipt.request_id, "taskId": receipt.task_id, "state": receipt.state,
            "createdAt": receipt.created_at, "eventSeq": receipt.event_seq,
        })

    def _control(self, action: str, device: str, digest: bytes, task_id: str, body: dict) -> Response:
        def authorize(connection, device_id, target):
            self.access.authenticate(connection, digest)
            if not self.access.visible_task(connection, device_id, target)["can_control"]:
                raise StoreError("FORBIDDEN")

        fields = {}
        if action == "messages":
            _fields(body, "requestId kind text", "decisionId")
            operation = self.store.add_message
            fields = {"kind": body["kind"], "text": body["text"], "decision_id": body.get("decisionId")}
        else:
            _fields(body, "requestId")
            operation = self.store.cancel_task if action == "cancel" else self.store.retry_task
        receipt = operation(
            device_id=device, request_id=body["requestId"], task_id=task_id,
            authorize=authorize, **fields,
        )
        data = {"requestId": receipt.request_id, "taskId": receipt.task_id, "state": receipt.state,
                "eventSeq": receipt.event_seq}
        if receipt.message_id is not None:
            data["messageId"] = receipt.message_id
        return Response(202, data)


async def app(scope, receive, send):
    """Serve liveness with no configured local state."""
    if scope["type"] != "http":
        raise RuntimeError("Only HTTP is supported")
    if scope["path"] != "/healthz":
        response = _error(StoreError("NOT_FOUND"))
    elif scope["method"] != "GET":
        response = _error(RequestError("METHOD_NOT_ALLOWED", (b"allow", b"GET")))
    else:
        response = Response(200, {"status": "ok"})
    await _send(send, response)

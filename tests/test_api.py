from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier, Event
from unittest.mock import patch
from urllib.parse import urlencode, urlsplit
from uuid import uuid4
import asyncio
import hmac
import json
import os
import re
import secrets
import shutil
import unittest

from agentset_mobile import _schema
from agentset_mobile._access import DEFAULT_PERMISSIONS
from agentset_mobile._artifacts import MAX_FILE_BYTES, MAX_TOTAL_BYTES
from agentset_mobile._projections import AgentReadiness
from agentset_mobile.app import Limits, PrivateAPI, RequestBudget
from agentset_mobile.coordinator import Adapter, Coordinator
from agentset_mobile.store import ProjectConfig, Store, StoreError, _append_event, resolve_baseline

from test_coordinator import ScopeDouble, git


ORIGIN = "https://phone.example.test"
API_SPEC = (Path(__file__).resolve().parents[1] / "docs/spec/api.md").read_text(encoding="utf-8")


def examples(method, path):
    """Read the actual request and response examples from the public contract."""
    start = f"`{method} {path}` →"
    section = API_SPEC.split(start, 1)[1]
    section = re.split(r"^\x60(?:GET|POST) /v1/|^## ", section, maxsplit=1, flags=re.MULTILINE)[0]
    return [json.loads(block) for block in re.findall(r"```json\n(.*?)\n```", section, re.DOTALL)]


@dataclass(frozen=True)
class Reply:
    status: int
    headers: dict
    raw: bytes

    @property
    def body(self):
        return json.loads(self.raw)


async def request(app, method, url, *, body=None, raw=None, cookie=None, csrf=None,
                  headers=None, chunks=None, stall=False, on_chunk=None):
    url = urlsplit(url)
    request_headers = headers if headers is not None else [
        (b"host", urlsplit(ORIGIN).netloc.encode()),
        *(([(b"origin", ORIGIN.encode()), (b"content-type", b"application/json")])
          if method == "POST" else []),
    ]
    if cookie is not None:
        request_headers = [*request_headers, (b"cookie", cookie)]
    if csrf is not None:
        request_headers = [*request_headers, (b"x-csrf-token", csrf.encode())]
    if chunks is None:
        raw = raw if raw is not None else json.dumps(body, ensure_ascii=False).encode()
        chunks = [raw]
    pending = iter(chunks)
    count = 0
    sent = []

    async def receive():
        nonlocal count
        chunk = next(pending, None)
        if chunk is None:
            if stall:
                await asyncio.sleep(10)
            return {"type": "http.disconnect"}
        count += 1
        return {"type": "http.request", "body": chunk, "more_body": stall or count < len(chunks)}

    async def send(message):
        sent.append(message)
        if on_chunk is not None and message["type"] == "http.response.body":
            on_chunk(message)

    await app({
        "type": "http", "scheme": "https", "method": method, "path": url.path,
        "query_string": url.query.encode(), "headers": request_headers,
    }, receive, send)
    return Reply(sent[0]["status"], dict(sent[0]["headers"]), b"".join(part["body"] for part in sent[1:]))


@dataclass(frozen=True)
class Phone:
    id: str
    cookie: bytes
    csrf: str


class PrivateAPITest(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        repository = self.root / "repository"
        repository.mkdir()
        git(repository, "init", "--initial-branch=main", "--template=")
        git(repository, "commit", "--allow-empty", "-m", "Initial fixture")
        self.start_ms = int(datetime(2026, 1, 1, 12, tzinfo=UTC).timestamp()) * 1000
        self.now_ms = self.start_ms
        self.store = self.open_store()
        self.config = ProjectConfig(
            name="Community website", repository=str(repository), baseline_ref="refs/heads/main",
            adapters=("claude_code",), timeout_seconds=300, storage_bytes=1024 * 1024,
            compute_seconds=300,
        )
        self.project = self.store.register_project(self.config)
        self.api = self.open_api()
        self.bindings = {"proj_example": self.project.id, "host_example": self.store.host_id}

    def open_store(self, **options):
        return Store(
            self.root / "state.sqlite3", monotonic_ms=lambda: self.now_ms - self.start_ms,
            utc_ms=lambda: self.now_ms, boot_id="fixture-boot", **options,
        )

    def open_api(self, **options):
        return PrivateAPI(self.store, origin=ORIGIN, host_label="My task host", **options)

    def call(self, method, path, *, phone=None, **fields):
        if phone is not None:
            fields.setdefault("cookie", phone.cookie)
            if method == "POST":
                fields.setdefault("csrf", phone.csrf)
        reply = asyncio.run(request(self.api, method, path, **fields))
        self.assertEqual(reply.headers[b"cache-control"], b"no-store")
        self.assertEqual(reply.headers[b"x-content-type-options"], b"nosniff")
        if reply.status != 204 and b"content-disposition" not in reply.headers:
            self.assertEqual(reply.headers[b"content-type"], b"application/json")
        return reply

    def error(self, status, code, reply):
        self.assertEqual(reply.status, status, reply.raw)
        self.assertEqual(reply.body["error"]["code"], code)
        self.assertIsInstance(reply.body["error"]["message"], str)
        return reply

    def claim_body(self, *, grants=None, label="Phone fixture", reclaim=None):
        if grants is None:
            grants = {self.project.id: DEFAULT_PERMISSIONS}
        invite = self.api.access.issue_invite(grants, reclaim_device_id=reclaim)
        return {
            "invite": invite, "pairingId": str(uuid4()), "proof": secrets.token_urlsafe(32),
            "deviceLabel": label,
        }

    def complete(self, claim):
        return self.call("POST", "/v1/pair/complete",
                         body={key: claim[key] for key in ("pairingId", "proof")})

    def session_phone(self, paired):
        self.assertEqual(paired.status, 200, paired.raw)
        cookie = paired.headers[b"set-cookie"].split(b";", 1)[0]
        session = self.call("GET", "/v1/session", cookie=cookie)
        self.assertEqual(session.status, 200, session.raw)
        self.assertEqual(session.body["deviceId"], paired.body["deviceId"])
        return Phone(session.body["deviceId"], cookie, session.body["csrfToken"])

    def pair_phone(self, **options):
        claim = self.claim_body(**options)
        paired = self.call("POST", "/v1/pair", body=claim)
        self.assertEqual(paired.status, 202, paired.raw)
        self.api.access.approve(claim["pairingId"])
        return self.session_phone(self.complete(claim))

    def create_body(self, **fields):
        return {
            "requestId": str(uuid4()), "projectId": self.project.id,
            "text": "检查 café 的排版 🧪", **fields,
        }

    def create(self, phone, **fields):
        result = self.call("POST", "/v1/tasks", body=self.create_body(**fields), phone=phone)
        self.assertEqual(result.status, 202, result.raw)
        return result.body["taskId"]

    def assert_example(self, example, actual):
        def normalize(value, bindings):
            if isinstance(value, dict):
                return {key: normalize(item, bindings) for key, item in value.items()}
            if isinstance(value, list):
                return [normalize(item, bindings) for item in value]
            if isinstance(value, str):
                return bindings.get(value, value.removesuffix(".000Z") + "Z"
                                    if value.endswith(".000Z") else value)
            return value

        self.assertEqual(normalize(example, self.bindings), normalize(actual, {}))

    def coordinator(self):
        supervisor = ScopeDouble()
        coordinator = Coordinator(
            self.store, self.root / "runtime", {"claude_code": Adapter((shutil.which("true"),))},
            supervisor=supervisor,
        )
        self.addCleanup(coordinator.close)
        return coordinator, supervisor

    def test_documented_pair_session_project_and_health_examples(self):
        pair, expected_pending = examples("POST", "/v1/pair")
        complete, expected_paired = examples("POST", "/v1/pair/complete")
        pair["invite"] = self.api.access.issue_invite({self.project.id: DEFAULT_PERMISSIONS})
        pending = self.call("POST", "/v1/pair", body=pair)
        self.assertEqual(pending.status, 202)
        self.assert_example(expected_pending, pending.body)
        self.assertEqual(self.api.access.pending()[0]["deviceLabel"], pair["deviceLabel"])
        self.assertEqual(self.api.access.pending()[0]["pairingId"], pair["pairingId"])

        self.api.access.approve(pair["pairingId"])
        self.now_ms += 60_000
        completed = self.call("POST", "/v1/pair/complete", body=complete)
        phone = self.session_phone(completed)
        self.bindings.update({"dev_example": phone.id, "example-session-csrf-token": phone.csrf})
        self.assert_example(expected_paired, completed.body)
        self.assert_example(examples("GET", "/v1/session")[0],
                            self.call("GET", "/v1/session", phone=phone).body)
        self.assert_example(examples("GET", "/v1/projects")[0],
                            self.call("GET", "/v1/projects", phone=phone).body)

        self.now_ms += 60_000
        self.api.projections.record_readiness(
            "ready", {self.project.id: AgentReadiness("claude_code", "needs_login", "AGENT_AUTH_REQUIRED")},
        )
        self.assert_example(examples("GET", "/v1/health")[0],
                            self.call("GET", "/v1/health", phone=phone).body)
        logout = self.call("POST", "/v1/logout", body={}, phone=phone)
        self.assertEqual((logout.status, logout.raw), (204, b""))
        for attribute in (b"Max-Age=0", b"Path=/", b"Secure", b"HttpOnly", b"SameSite=Strict"):
            self.assertIn(attribute, logout.headers[b"set-cookie"])

    def test_documented_task_message_event_cancel_and_retry_examples(self):
        phone = self.pair_phone()
        create, created = examples("POST", "/v1/tasks")
        create["projectId"] = self.project.id
        self.now_ms += 180_000
        result = self.call("POST", "/v1/tasks", phone=phone, body=create)
        self.assertEqual(result.status, 202)
        task = result.body["taskId"]
        path = f"/v1/tasks/{task}"
        self.bindings["tsk_example"] = task
        self.assert_example(created, result.body)

        coordinator, supervisor = self.coordinator()
        self.now_ms += 2000
        coordinator.tick()
        waiting, _ = examples("GET", "/v1/tasks/{taskId}")
        decision = waiting["activeDecision"]
        supervisor.exit(json.dumps({
            "outcome": "needs_input", "summary": "A page is needed",
            "question": decision["question"], "choices": decision["choices"],
        }).encode())
        self.now_ms += 58_000
        coordinator.tick()
        detail = self.call("GET", path, phone=phone)
        self.assertEqual(detail.status, 200)
        self.bindings["dec_example"] = detail.body["activeDecision"]["decisionId"]
        self.assert_example(waiting, detail.body)
        self.assert_example(examples("GET", "/v1/tasks?limit=25&cursor=…")[0],
                            self.call("GET", "/v1/tasks?limit=25", phone=phone).body)
        self.assert_example(examples("GET", "/v1/tasks/{taskId}/events?after=2&limit=25")[0],
                            self.call("GET", f"{path}/events?after=2&limit=25", phone=phone).body)

        answer, answered = examples("POST", "/v1/tasks/{taskId}/messages")
        answer["decisionId"] = self.bindings["dec_example"]
        reply = self.call("POST", f"{path}/messages", phone=phone, body=answer)
        self.assertEqual(reply.status, 202)
        self.bindings["msg_example"] = reply.body["messageId"]
        self.assert_example(answered, reply.body)
        self.assertEqual(self.call("POST", f"{path}/messages", phone=phone, body=answer).body,
                         reply.body)
        stale = self.error(409, "DECISION_STALE", self.call(
            "POST", f"{path}/messages", phone=phone, body={**answer, "requestId": str(uuid4())},
        ))
        sample_error = json.loads(re.search(
            r"^\x60\x60\x60json\n(.*?)\n\x60\x60\x60",
            API_SPEC.split("## Stable errors and reasons", 1)[1], re.DOTALL | re.MULTILINE,
        ).group(1))
        self.assert_example(sample_error, stale.body)

        coordinator.tick()
        cancel, canceled = examples("POST", "/v1/tasks/{taskId}/cancel")
        reply = self.call("POST", f"{path}/cancel", phone=phone, body=cancel)
        self.assertEqual(reply.status, 202)
        self.assert_example(canceled, reply.body)
        coordinator.tick()

        interrupted = self.create(phone)
        claim = self.store.claim_next(owner_id="fixture", ready_projects={self.project.id}, lease_seconds=30)
        self.assertEqual(claim.task_id, interrupted)
        self.store.mark_launch_possible(claim)
        for _ in range(7):
            self.store.record_progress(claim, "Checked a fixture milestone.")
        self.store.settle_scope(claim, empty=True)
        self.bindings["tsk_interrupted"] = interrupted
        retry, retried = examples("POST", "/v1/tasks/{taskId}/retry")
        self.assertTrue(self.call("GET", f"/v1/tasks/{interrupted}", phone=phone).body["canRetry"])
        reply = self.call("POST", f"/v1/tasks/{interrupted}/retry", phone=phone, body=retry)
        self.assertEqual(reply.status, 202)
        self.assert_example(retried, reply.body)

    def test_success_projection_uses_verified_summary_and_check(self):
        phone = self.pair_phone()
        project = self.store.register_project(
            replace(self.config, validation_command=(shutil.which("true"),)), project_id=self.project.id,
        )
        task = self.create(phone)
        coordinator, supervisor = self.coordinator()
        coordinator.tick()
        _, success = examples("GET", "/v1/tasks/{taskId}")
        supervisor.exit(json.dumps({
            "outcome": "complete", "summary": success["result"]["summary"],
        }).encode())
        coordinator.tick()
        coordinator.tick()
        supervisor.exit(raw=b"")
        coordinator.tick()
        detail = self.call("GET", f"/v1/tasks/{task}", phone=phone).body
        self.assertEqual(detail["state"], "succeeded")
        self.assertIsNone(detail["activeDecision"])
        check, = detail["artifacts"]
        self.assertEqual(check["name"], "check.txt")
        evidence = self.call("GET", f"/v1/tasks/{task}/artifacts/{check['artifactId']}", phone=phone)
        self.assertEqual(evidence.status, 200)
        self.assertEqual(sha256(evidence.raw).hexdigest(), check["sha256"])
        self.assertIn(b"Project validation: passed", evidence.raw)
        self.assertEqual(detail["result"]["summary"], success["result"]["summary"])
        self.assertEqual(detail["result"]["baseCommit"], self.store.get_task(task).base_commit)
        self.assertEqual(detail["result"]["checks"][0]["status"],
                         success["result"]["checks"][0]["status"])
        events = self.call("GET", f"/v1/tasks/{task}/events", phone=phone).body["items"]
        result = next(event for event in events if event["type"] == "result")
        self.assertEqual(result["data"], {"summary": detail["result"]["summary"]})
        self.assertEqual(project.id, detail["projectId"])

    def test_publication_crashes_roll_back_and_recover_the_durable_snapshot(self):
        phone = self.pair_phone()
        path = f"/v1/tasks/{self.create(phone)}"
        coordinator, supervisor = self.coordinator()
        coordinator.tick()
        workspace = supervisor.launches[-1][1]
        (workspace.output / "one.txt").write_bytes(b"one")
        (workspace.output / "two.txt").write_bytes(b"two")
        supervisor.exit(b'{"outcome":"complete","summary":"Done","outputs":["one.txt","two.txt"]}')

        def crash_on_second_file(data):
            if data == b"two":
                raise RuntimeError("Synthetic staging crash")
            return sha256(data)

        with patch("agentset_mobile.store.sha256", side_effect=crash_on_second_file):
            with self.assertRaisesRegex(RuntimeError, "staging crash"):
                coordinator.tick()
        with self.store._transaction() as connection:
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM artifacts").fetchone()[0], 0)
        self.assertEqual(self.call("GET", path, phone=phone).body["artifacts"], [])

        self.now_ms += Coordinator.LEASE_SECONDS * 1000
        restarted, _ = self.coordinator()

        def crash_in_publish(connection, task_id, at, kind, data):
            if kind == "artifacts_published":
                raise RuntimeError("Synthetic publication crash")
            return _append_event(connection, task_id, at, kind, data)

        with patch("agentset_mobile.store._append_event", side_effect=crash_in_publish):
            with self.assertRaisesRegex(RuntimeError, "publication crash"):
                restarted.tick()
        with self.store._transaction() as connection:
            staged = connection.execute("SELECT id, published FROM artifacts ORDER BY ordinal").fetchall()
        self.assertEqual([row["published"] for row in staged], [0, 0])
        self.error(404, "NOT_FOUND", self.call("GET", f"{path}/artifacts/{staged[0]['id']}", phone=phone))
        detail = self.call("GET", path, phone=phone).body
        self.assertEqual((detail["state"], detail["artifacts"], detail["result"]), ("running", [], None))

        (workspace.output / "one.txt").write_bytes(b"edited after staging")
        self.now_ms += Coordinator.LEASE_SECONDS * 1000
        restarted, _ = self.coordinator()
        restarted.tick()
        detail = self.call("GET", path, phone=phone).body
        self.assertEqual(detail["state"], "succeeded")
        self.assertEqual([item["artifactId"] for item in detail["artifacts"]], [row["id"] for row in staged])
        self.assertEqual(self.call("GET", f"{path}/artifacts/{staged[0]['id']}", phone=phone).raw, b"one")
        events = self.call("GET", f"{path}/events", phone=phone).body["items"]
        published = [event["data"] for event in events if event["type"] == "artifacts_published"]
        self.assertEqual(published, [{"artifactIds": [row["id"] for row in staged]}])
        self.assertEqual(len(supervisor.launches), 1)

    def test_untrusted_outputs_never_publish_a_partial_manifest(self):
        phone = self.pair_phone()
        self.store.register_project(
            replace(self.config, storage_bytes=2 * MAX_TOTAL_BYTES), project_id=self.project.id,
        )
        coordinator, supervisor = self.coordinator()
        for case, reason in (
            ("malformed", "AGENT_PROTOCOL_ERROR"),
            ("traversal", "AGENT_PROTOCOL_ERROR"),
            ("symlink", "OUTPUT_UNAVAILABLE"),
            ("linked directory", "OUTPUT_UNAVAILABLE"),
            ("hard link", "OUTPUT_UNAVAILABLE"),
            ("FIFO", "OUTPUT_UNAVAILABLE"),
            ("directory", "OUTPUT_UNAVAILABLE"),
            ("unsupported", "OUTPUT_UNAVAILABLE"),
            ("duplicate", "OUTPUT_UNAVAILABLE"),
            ("binary", "OUTPUT_UNAVAILABLE"),
            ("sensitive", "OUTPUT_UNAVAILABLE"),
            ("file quota", "CAPACITY_UNAVAILABLE"),
            ("total quota", "CAPACITY_UNAVAILABLE"),
            ("count quota", "CAPACITY_UNAVAILABLE"),
        ):
            with self.subTest(case=case):
                path = f"/v1/tasks/{self.create(phone)}"
                coordinator.tick()
                scope, workspace, _, _ = supervisor.launches[-1]
                output = workspace.output
                (output / "good.txt").write_bytes(b"Safe file.")
                outputs = ["good.txt", "bad.txt"]
                bad = output / "bad.txt"
                match case:
                    case "malformed":
                        outputs = {"name": "bad.txt"}
                    case "traversal":
                        outputs[1] = "../bad.txt"
                    case "symlink":
                        bad.symlink_to(output / "good.txt")
                    case "linked directory":
                        bad.symlink_to(output, target_is_directory=True)
                        outputs[1] = "bad.txt/good.txt"
                    case "hard link":
                        os.link(output / "good.txt", bad)
                    case "FIFO":
                        os.mkfifo(bad)
                    case "directory":
                        bad.mkdir()
                    case "unsupported":
                        outputs[1] = "script.exe"
                        (output / outputs[1]).write_bytes(b"data")
                    case "duplicate":
                        bad.mkdir()
                        outputs[1] = "bad.txt/GOOD.txt"
                        (output / outputs[1]).write_bytes(b"duplicate")
                    case "binary":
                        bad.write_bytes(b"binary\x00")
                    case "sensitive":
                        bad.write_text("token=fixture_secret_value")
                    case "file quota":
                        bad.write_bytes(b"x" * (MAX_FILE_BYTES + 1))
                    case "total quota":
                        outputs += ["another.txt", "last.txt"]
                        for name in outputs[1:]:
                            (output / name).write_bytes(b"x" * (MAX_TOTAL_BYTES // 3 + 1))
                    case "count quota":
                        outputs = [f"{number}.txt" for number in range(16)]
                        for name in outputs:
                            (output / name).write_bytes(b"data")
                supervisor.exit(json.dumps({
                    "outcome": "complete", "summary": "Done", "outputs": outputs, "report": "Review.",
                }).encode())
                coordinator.tick()
                detail = self.call("GET", path, phone=phone).body
                self.assertEqual((detail["state"], detail["reasonCode"]), ("failed", reason))
                self.assertEqual((detail["artifacts"], detail["result"]), ([], None))
                self.assertTrue((output / "good.txt").is_file())
                self.assertIn(scope, supervisor.outputs)
        with self.store._transaction() as connection:
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM artifacts").fetchone()[0], 0)

    def test_baseline_patch_and_downloads_survive_workspace_mutation(self):
        phone = self.pair_phone()
        repository = Path(self.config.repository)
        (repository / "tracked.txt").write_text("baseline\n")
        (repository / ".gitignore").write_text("ignored.txt\n")
        git(repository, "add", ".")
        git(repository, "commit", "-m", "Add publication fixture")
        task = self.create(phone)
        path = f"/v1/tasks/{task}"
        (repository / "tracked.txt").write_text("later source version\n")
        git(repository, "commit", "-am", "Advance source")

        coordinator, supervisor = self.coordinator()
        coordinator.tick()
        workspace = supervisor.launches[-1][1]
        (workspace.checkout / "tracked.txt").write_text("checkout edit\n")
        (workspace.checkout / "[new].txt").write_text("untracked edit\n")
        (workspace.checkout / "ignored.txt").write_text("ignored edit\n")
        output = workspace.output / "résumé.html"
        snapshot = "<p>Review complete.</p>".encode("utf-8")
        output.write_bytes(snapshot)
        supervisor.exit(json.dumps({
            "outcome": "complete", "summary": "Done", "outputs": [output.name],
        }).encode())
        with patch.object(coordinator.workspaces, "remove_published", side_effect=OSError("Fixture retention")):
            coordinator.tick()
            coordinator.close()
        detail = self.call("GET", path, phone=phone).body
        self.assertEqual(detail["state"], "succeeded")
        evidence, report = detail["artifacts"]
        self.assertEqual(evidence["name"], "changes.patch")
        diff = self.call("GET", f"{path}/artifacts/{evidence['artifactId']}", phone=phone)
        self.assertEqual(diff.status, 200)
        self.assertEqual(sha256(diff.raw).hexdigest(), evidence["sha256"])
        for content in (b"-baseline\n", b"+checkout edit\n", b"[new].txt", b"+untracked edit\n"):
            self.assertIn(content, diff.raw)
        for content in (b"later source version", b"ignored edit"):
            self.assertNotIn(content, diff.raw)

        download = f"{path}/artifacts/{report['artifactId']}"
        first = self.call("GET", download, phone=phone)
        output.write_bytes(b"later workspace version")
        self.store = self.open_store()
        self.api = self.open_api()
        second = self.call("GET", download, phone=phone)
        self.assertEqual(first, second)
        self.assertEqual((second.status, second.raw), (200, snapshot))
        self.assertEqual(report["sha256"], sha256(second.raw).hexdigest())
        self.assertEqual(report["sizeBytes"], len(second.raw))
        self.assertEqual(second.headers[b"content-length"], str(len(second.raw)).encode())
        self.assertEqual(second.headers[b"content-type"], b"text/html")
        self.assertIn(b"filename*=UTF-8''r%C3%A9sum%C3%A9.html", second.headers[b"content-disposition"])
        self.assertIn(b"sandbox", second.headers[b"content-security-policy"])

    def test_attachment_scope_removal_and_active_revocation(self):
        phone = self.pair_phone()
        guest = self.pair_phone(grants={self.project.id: (*DEFAULT_PERMISSIONS, "read_shared")})
        task = self.create(phone)
        other = self.create(phone)
        path = f"/v1/tasks/{task}"
        coordinator, supervisor = self.coordinator()
        coordinator.tick()
        workspace = supervisor.launches[-1][1]
        payload = (b"Reviewable evidence.\n" * 10_000)
        (workspace.output / "summary.txt").write_bytes(payload)
        (workspace.output / "empty.txt").write_bytes(b"")
        supervisor.exit(b'{"outcome":"complete","summary":"Done","outputs":["summary.txt","empty.txt"]}')
        coordinator.tick()
        first, empty = self.call("GET", path, phone=phone).body["artifacts"]
        artifact = first["artifactId"]
        download = f"{path}/artifacts/{artifact}"
        self.error(404, "NOT_FOUND", self.call("GET", download, phone=guest))
        self.error(404, "NOT_FOUND", self.call("GET", f"/v1/tasks/{other}/artifacts/{artifact}", phone=phone))
        self.api.access.set_share(task, guest.id, "read")
        self.assertEqual(self.call("GET", download, phone=guest).raw, payload)
        self.api.access.set_share(task, guest.id, None)
        self.error(404, "NOT_FOUND", self.call("GET", download, phone=guest))

        empty_id = empty["artifactId"]
        empty_url = f"{path}/artifacts/{empty_id}"
        self.assertEqual(self.call("GET", empty_url, phone=phone).raw, b"")
        self.store.remove_artifact(task, empty_id)
        self.store.remove_artifact(task, empty_id)
        self.error(410, "ARTIFACT_UNAVAILABLE", self.call("GET", empty_url, phone=phone))
        self.error(404, "NOT_FOUND", self.call("GET", empty_url, phone=guest))
        self.assertEqual(self.call("GET", path, phone=phone).body["artifacts"],
                         [first, {**empty, "available": False}])
        events = self.call("GET", f"{path}/events", phone=phone).body["items"]
        self.assertEqual([event["data"] for event in events if event["type"] == "artifact_removed"],
                         [{"artifactIds": [empty_id]}])

        def revoke_on_first_chunk(message):
            self.assertTrue(message["more_body"])
            self.api.access.revoke(phone.id)

        partial = self.call("GET", download, phone=phone, on_chunk=revoke_on_first_chunk)
        self.assertEqual(partial.status, 200)
        self.assertLess(len(partial.raw), len(payload))
        self.assertTrue(partial.raw and payload.startswith(partial.raw))
        self.error(401, "AUTH_REQUIRED", self.call("GET", download, phone=phone))
        self.api.access.set_share(task, guest.id, "read")
        self.assertEqual(self.call("GET", download, phone=guest).raw, payload)

    def test_concurrent_invite_binding_and_invalid_claims(self):
        first = self.claim_body()
        second = {**first, "pairingId": str(uuid4()), "proof": secrets.token_urlsafe(32)}
        barrier = Barrier(2, timeout=5)

        def pair(claim):
            barrier.wait()
            return self.call("POST", "/v1/pair", body=claim)

        with ThreadPoolExecutor(max_workers=2) as pool:
            replies = list(pool.map(pair, (first, second)))
        self.assertEqual(sorted(reply.status for reply in replies), [202, 410])
        winner, loser = (first, second) if replies[0].status == 202 else (second, first)
        self.error(410, "PAIR_INVALID", self.complete(loser))
        pending = self.error(409, "PAIR_APPROVAL_PENDING", self.complete(winner))
        self.assertIn(b"retry-after", pending.headers)
        self.error(401, "AUTH_REQUIRED", self.call("GET", "/v1/projects"))
        self.error(410, "PAIR_INVALID", self.call(
            "POST", "/v1/pair", body={**winner, "deviceLabel": "A different label"},
        ))
        self.error(410, "PAIR_INVALID", self.complete({**winner, "proof": secrets.token_urlsafe(32)}))
        with self.assertRaisesRegex(StoreError, "FORBIDDEN"):
            self.api.access.approve(winner["pairingId"], {self.project.id: ("read_shared",)})
        self.api.access.reject(winner["pairingId"])
        self.error(410, "PAIR_INVALID", self.complete(winner))

        expired = self.claim_body()
        self.now_ms += 600_000
        self.error(410, "PAIR_INVALID", self.call("POST", "/v1/pair", body=expired))

    def test_invite_compares_even_a_wrong_secret_against_the_selected_digest(self):
        claim = self.claim_body()
        selector, secret = claim["invite"].split(".")
        wrong_secret = ("A" if secret[0] != "A" else "B") + secret[1:]
        forged = {**claim, "invite": f"{selector}.{wrong_secret}"}

        with patch("agentset_mobile._access.hmac.compare_digest", wraps=hmac.compare_digest) as compare:
            self.error(410, "PAIR_INVALID", self.call("POST", "/v1/pair", body=forged))
            compare.assert_called_once_with(sha256(wrong_secret.encode()).digest(),
                                            sha256(secret.encode()).digest())

        self.assertEqual(self.api.access.pending(), [])
        self.assertEqual(self.call("POST", "/v1/pair", body=claim).status, 202)

    def test_unexpired_invites_issued_before_selector_migration_still_pair(self):
        database = self.root / "previous.sqlite3"
        secret = secrets.token_urlsafe(32)
        with patch.object(_schema, "MIGRATIONS", _schema.MIGRATIONS[:_schema.PRIVATE_API_VERSION]):
            previous = Store(database, utc_ms=lambda: self.now_ms)
        with previous._transaction(write=True) as connection:
            connection.execute(
                "INSERT INTO invites (invite_digest, expires_ms, ceiling) VALUES (?, ?, '{}')",
                (sha256(secret.encode()).digest(), self.now_ms + 600_000),
            )
        self.store = Store(database, utc_ms=lambda: self.now_ms)
        self.api = self.open_api()
        claim = {
            "invite": secret, "pairingId": str(uuid4()), "proof": secrets.token_urlsafe(32),
            "deviceLabel": "Phone fixture",
        }
        self.assertEqual(self.call("POST", "/v1/pair", body=claim).status, 202)
        self.api.access.approve(claim["pairingId"])
        self.session_phone(self.complete(claim))

    def test_lost_enrollment_responses_and_cookie_replay_across_restart(self):
        claim = self.claim_body()
        initial = self.call("POST", "/v1/pair", body=claim)
        self.store = self.open_store()
        self.api = self.open_api()
        replay = self.call("POST", "/v1/pair", body=claim)
        self.assertEqual((replay.status, replay.raw), (202, initial.raw))
        self.api.access.approve(claim["pairingId"])
        completed = self.complete(claim)
        self.store = self.open_store()
        self.api = self.open_api()
        self.assertEqual(completed, self.complete(claim))
        header = completed.headers[b"set-cookie"]
        for attribute in (b"__Host-agentset_session=", b"Path=/", b"Secure", b"HttpOnly", b"SameSite=Strict"):
            self.assertIn(attribute, header)
        self.assertNotIn(b"Domain=", header)
        with self.store._transaction() as connection:
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM device_sessions").fetchone()[0], 1)
            values = connection.execute("SELECT invite_digest, proof_digest, session_digest FROM invites").fetchone()
            self.assertTrue(all(isinstance(value, bytes) and len(value) == 32 for value in values))
        cookie = header.split(b";", 1)[0]
        self.assertEqual(self.call("GET", "/v1/projects", cookie=cookie).status, 200)
        self.error(410, "PAIR_INVALID", self.complete(claim))

    def test_session_reclaim_preserves_identity_and_receipt_namespace(self):
        self.api = self.open_api(session_seconds=10)
        phone = self.pair_phone()
        body = self.create_body()
        receipt = self.call("POST", "/v1/tasks", phone=phone, body=body)
        self.assertEqual(receipt.status, 202)
        self.now_ms += 10_000
        self.error(401, "AUTH_REQUIRED", self.call("GET", "/v1/session", phone=phone))
        self.error(401, "AUTH_REQUIRED", self.call("POST", "/v1/tasks", phone=phone, body=body))
        recovered = self.pair_phone(reclaim=phone.id)
        self.assertEqual(recovered.id, phone.id)
        self.assertNotEqual(recovered.cookie, phone.cookie)
        self.assertNotEqual(recovered.csrf, phone.csrf)
        self.error(403, "CSRF_INVALID",
                   self.call("POST", "/v1/tasks", phone=recovered, csrf=phone.csrf, body=body))
        self.assertEqual(self.call("POST", "/v1/tasks", phone=recovered, body=body).raw, receipt.raw)
        replacement = self.pair_phone()
        self.assertNotEqual(replacement.id, phone.id)
        replacement_receipt = self.call("POST", "/v1/tasks", phone=replacement, body=body)
        self.assertEqual(replacement_receipt.status, 202)
        self.assertNotEqual(replacement_receipt.body["taskId"], receipt.body["taskId"])

        claim = self.claim_body()
        self.call("POST", "/v1/pair", body=claim)
        self.api.access.approve(claim["pairingId"])
        self.assertEqual(self.complete(claim).status, 200)
        self.now_ms += 10_000
        self.error(410, "PAIR_INVALID", self.complete(claim))

    def test_revoke_invalidates_sessions_and_pending_reclaim_during_admission(self):
        phone = self.pair_phone()
        other = self.pair_phone()
        admitted = self.create(phone)
        reclaim = self.claim_body(reclaim=phone.id)
        self.assertEqual(self.call("POST", "/v1/pair", body=reclaim).status, 202)
        self.api.access.approve(reclaim["pairingId"])
        started, release = Event(), Event()
        body = self.create_body()

        def pause_git(*args):
            started.set()
            if not release.wait(5):
                raise TimeoutError("Fixture did not release Git")
            return resolve_baseline(*args)

        with patch("agentset_mobile.store.resolve_baseline", side_effect=pause_git):
            with ThreadPoolExecutor(max_workers=1) as pool:
                future = pool.submit(self.call, "POST", "/v1/tasks", phone=phone, body=body)
                try:
                    self.assertTrue(started.wait(5))
                    self.api.access.revoke(phone.id)
                finally:
                    release.set()
                self.error(401, "AUTH_REQUIRED", future.result(timeout=5))

        self.error(401, "AUTH_REQUIRED", self.call("GET", "/v1/session", phone=phone))
        self.error(401, "AUTH_REQUIRED", self.call("GET", f"/v1/tasks/{admitted}/events", phone=phone))
        self.error(410, "PAIR_INVALID", self.complete(reclaim))
        self.assertEqual(self.call("GET", "/v1/session", phone=other).status, 200)
        with self.assertRaisesRegex(StoreError, "NOT_FOUND"):
            self.claim_body(reclaim=phone.id)
        self.assertEqual(self.store.get_task(admitted).state, "queued")
        with self.store._transaction() as connection:
            row = connection.execute("SELECT 1 FROM operation_receipts WHERE request_id = ?",
                                     (body["requestId"],)).fetchone()
            self.assertIsNone(row)

    def test_cross_device_visibility_control_and_replay_follow_current_grants(self):
        owner = self.pair_phone()
        all_permissions = (*DEFAULT_PERMISSIONS, "read_shared", "control_shared")
        guest = self.pair_phone(grants={self.project.id: all_permissions})
        task = self.create(owner)
        path = f"/v1/tasks/{task}"
        message = {"requestId": str(uuid4()), "kind": "guidance", "text": "Use contrasting text."}
        for suffix in ("", "/events"):
            self.error(404, "NOT_FOUND", self.call("GET", path + suffix, phone=guest))
        self.assertEqual(self.call("GET", "/v1/tasks", phone=guest).body["items"], [])
        self.error(404, "NOT_FOUND", self.call("POST", f"{path}/messages", phone=guest, body=message))
        self.error(404, "NOT_FOUND", self.call(
            "POST", "/v1/tasks", phone=guest, body=self.create_body(parentTaskId=task),
        ))

        self.api.access.set_share(task, guest.id, "read")
        self.assertEqual(self.call("GET", path, phone=guest).status, 200)
        self.assertEqual(self.call("GET", f"{path}/events", phone=guest).status, 200)
        self.error(403, "FORBIDDEN", self.call("POST", f"{path}/messages", phone=guest, body=message))
        self.error(409, "STATE_CONFLICT", self.call(
            "POST", "/v1/tasks", phone=guest, body=self.create_body(parentTaskId=task),
        ))

        self.api.access.set_share(task, guest.id, "control")
        submitted = self.call("POST", f"{path}/messages", phone=guest, body=message)
        self.assertEqual(submitted.status, 202)
        self.api.access.set_grants(guest.id, {self.project.id: ("read_shared",)})
        self.error(403, "FORBIDDEN", self.call("POST", f"{path}/messages", phone=guest, body=message))
        self.error(403, "FORBIDDEN", self.call("POST", "/v1/tasks", phone=guest, body=self.create_body()))
        self.api.access.set_grants(guest.id, {self.project.id: all_permissions})
        self.assertEqual(self.call("POST", f"{path}/messages", phone=guest, body=message).raw,
                         submitted.raw)
        self.api.access.set_share(task, guest.id, None)
        self.error(404, "NOT_FOUND", self.call("POST", f"{path}/messages", phone=guest, body=message))
        self.assertEqual(self.call("GET", path, phone=owner).status, 200)

    def test_parent_same_project_final_and_visible_for_new_operations_and_replay(self):
        owner = self.pair_phone()
        alternate = self.store.register_project(replace(self.config, name="Another project"))
        guest = self.pair_phone(grants={
            self.project.id: (*DEFAULT_PERMISSIONS, "read_shared"), alternate.id: DEFAULT_PERMISSIONS,
        })
        parent = self.create(owner)
        canceled = self.call("POST", f"/v1/tasks/{parent}/cancel", phone=owner,
                             body={"requestId": str(uuid4())})
        self.assertEqual(canceled.body["state"], "canceled")
        self.api.access.set_share(parent, guest.id, "read")
        self.error(404, "NOT_FOUND", self.call(
            "POST", "/v1/tasks", phone=guest,
            body=self.create_body(projectId=alternate.id, parentTaskId=parent),
        ))
        body = self.create_body(parentTaskId=parent)
        child = self.call("POST", "/v1/tasks", phone=guest, body=body)
        self.assertEqual(child.status, 202)
        path = f"/v1/tasks/{child.body['taskId']}"
        self.assertEqual(self.call("GET", path, phone=guest).body["parentTaskId"], parent)
        self.api.access.set_share(parent, guest.id, None)
        self.error(404, "NOT_FOUND", self.call("POST", "/v1/tasks", phone=guest, body=body))
        self.assertIsNone(self.call("GET", path, phone=guest).body["parentTaskId"])

    def test_follow_up_freezes_parent_request_and_result_summary_for_the_worker(self):
        owner = self.pair_phone()
        guest = self.pair_phone(grants={self.project.id: (*DEFAULT_PERMISSIONS, "read_shared")})
        request_text = "界" * 5461 + "!"
        summary = "é" * 2048
        parent = self.create(owner, text=request_text)
        coordinator, supervisor = self.coordinator()
        coordinator.tick()
        supervisor.exit(json.dumps({
            "outcome": "complete", "summary": summary, "report": "Host-only evidence.",
        }, ensure_ascii=False).encode())
        coordinator.tick()
        self.assertEqual(self.store.get_task(parent).state, "succeeded")

        self.api.access.set_share(parent, guest.id, "read")
        git(Path(self.config.repository), "commit", "--allow-empty", "-m", "Advance baseline")
        child = self.create(guest, parentTaskId=parent, text="Follow up.")
        self.api.access.set_share(parent, guest.id, None)
        self.store = self.open_store()
        task = self.store.get_task(child)
        self.assertEqual((task.parent_text, task.parent_summary), (request_text, summary))
        self.assertNotEqual(task.base_commit, self.store.get_task(parent).base_commit)

        coordinator, supervisor = self.coordinator()
        coordinator.tick()
        (launch,) = supervisor.launches
        self.assertEqual(launch[3]["task"], "Follow up.")
        self.assertEqual(launch[3]["parent"], request_text)
        self.assertEqual(launch[3]["parentSummary"], summary)

    def test_origin_host_and_csrf_checks_cover_mutations_and_logout(self):
        phone = self.pair_phone()
        base = [(b"host", b"phone.example.test"), (b"content-type", b"application/json")]
        expected = (b"origin", ORIGIN.encode())
        body = self.create_body()
        for supplied in (
            [],
            [(b"origin", b"https://another.example.test")],
            [expected, expected],
            [(b"x-forwarded-origin", expected[1])],
        ):
            self.error(403, "ORIGIN_DENIED", self.call(
                "POST", "/v1/tasks", phone=phone, body=body, headers=base + supplied,
            ))
        self.error(403, "ORIGIN_DENIED", self.call(
            "POST", "/v1/tasks", phone=phone, body=body,
            headers=[(b"host", b"another.example.test"), (b"x-forwarded-host", b"phone.example.test"),
                     base[1], expected],
        ))
        for supplied in (None, "wrong"):
            self.error(403, "CSRF_INVALID", self.call("POST", "/v1/tasks", phone=phone, body=body, csrf=supplied))
        self.error(403, "CSRF_INVALID", self.call(
            "POST", "/v1/tasks", phone=phone, body=body,
            headers=base + [expected, (b"x-csrf-token", phone.csrf.encode())],
        ))
        self.error(403, "CSRF_INVALID", self.call("POST", "/v1/logout", phone=phone, body={}, csrf=None))
        self.assertEqual(self.call("POST", "/v1/tasks", phone=phone, body=body).status, 202)
        self.assertEqual(self.call("POST", "/v1/logout", phone=phone, body={}).status, 204)
        self.error(401, "AUTH_REQUIRED", self.call("GET", "/v1/session", phone=phone))
        repeated = self.call("POST", "/v1/logout", phone=phone, body={}, csrf=None)
        self.assertEqual((repeated.status, repeated.raw), (204, b""))
        self.error(403, "ORIGIN_DENIED",
                   self.call("POST", "/v1/logout", phone=phone, body={}, headers=base))

    def test_duplicate_operation_uuids_across_routes_and_after_state_advances(self):
        phone = self.pair_phone()
        body = self.create_body()
        first = self.call("POST", "/v1/tasks", phone=phone, body=body)
        self.assertEqual(first.status, 202)
        task = first.body["taskId"]
        path = f"/v1/tasks/{task}"
        replay = self.call("POST", "/v1/tasks", phone=phone, body={
            "parentTaskId": None, **dict(reversed(list(body.items()))),
        })
        self.assertEqual(first, replay)
        self.error(409, "IDEMPOTENCY_CONFLICT", self.call(
            "POST", f"{path}/cancel", phone=phone, body={"requestId": body["requestId"]},
        ))
        self.error(409, "IDEMPOTENCY_CONFLICT", self.call(
            "POST", "/v1/tasks", phone=phone, body={**body, "text": "Different"},
        ))

        message = {"requestId": str(uuid4()), "kind": "guidance", "text": body["text"]}
        accepted = self.call("POST", f"{path}/messages", phone=phone, body=message)
        self.assertEqual(accepted.status, 202)
        cancel = {"requestId": str(uuid4())}
        canceled = self.call("POST", f"{path}/cancel", phone=phone, body=cancel)
        self.assertEqual(canceled.body["state"], "canceled")
        self.assertEqual(self.call("POST", f"{path}/cancel", phone=phone, body=cancel), canceled)
        again = self.call("POST", f"{path}/cancel", phone=phone, body={"requestId": str(uuid4())})
        self.assertEqual(again.body["eventSeq"], canceled.body["eventSeq"])
        self.assertEqual(accepted, self.call("POST", f"{path}/messages", phone=phone,
                                             body={**message, "decisionId": None}))
        self.assertEqual(first, self.call("POST", "/v1/tasks", body=body, phone=phone))
        self.api.access.set_grants(phone.id, {self.project.id: ("read_own",)})
        self.error(403, "FORBIDDEN", self.call("POST", "/v1/tasks", body=body, phone=phone))
        self.error(403, "FORBIDDEN", self.call("POST", f"{path}/cancel", body=cancel, phone=phone))

    def test_pages_are_scoped_ordered_and_exclude_new_tasks_and_shares(self):
        phone = self.pair_phone(grants={self.project.id: (*DEFAULT_PERMISSIONS, "read_shared")})
        other = self.pair_phone()
        oldest = self.create(phone)
        hidden = self.create(other)
        middle = self.create(phone)
        newest = self.create(phone)
        path = "/v1/tasks?" + urlencode({"projectId": self.project.id, "limit": 1})
        initial = self.call("GET", path, phone=phone).body
        self.assertTrue(initial["hasMore"])
        self.assertEqual([item["taskId"] for item in initial["items"]], [newest])
        cursor = initial["nextCursor"]
        self.error(400, "INVALID_CURSOR", self.call("GET", f"{path}&cursor={cursor}", phone=other))
        self.error(400, "INVALID_CURSOR", self.call("GET", f"/v1/tasks?cursor={cursor}", phone=phone))
        wrong = ("A" if cursor[0] != "A" else "B") + cursor[1:]
        self.error(400, "INVALID_CURSOR", self.call("GET", f"{path}&cursor={wrong}", phone=phone))
        self.api.access.set_share(hidden, phone.id, "read")
        newer = self.create(phone)
        self.api = self.open_api()
        page = self.call("GET", f"{path}&cursor={cursor}", phone=phone).body
        self.assertEqual([item["taskId"] for item in page["items"]], [middle])
        last = self.call("GET", f"{path}&cursor={page['nextCursor']}", phone=phone).body
        self.assertEqual([item["taskId"] for item in last["items"]], [oldest])
        self.assertEqual((last["hasMore"], last["nextCursor"]), (False, None))
        fresh = self.call("GET", "/v1/tasks", phone=phone).body
        self.assertEqual([item["taskId"] for item in fresh["items"]], [newer, newest, middle, hidden, oldest])

        # Scope removal also takes effect when a client resumes a page.
        first = self.call("GET", path, phone=phone).body
        self.api.access.set_grants(phone.id, {self.project.id: ("read_shared",)})
        continuation = self.call("GET", f"{path}&cursor={first['nextCursor']}", phone=phone).body
        self.assertEqual([item["taskId"] for item in continuation["items"]], [hidden])

    def test_event_pages_resume_without_duplicates_and_preserve_unicode(self):
        phone = self.pair_phone()
        task = self.create(phone)
        path = f"/v1/tasks/{task}/events"
        text = "保持 café — 手机屏幕 🧪"
        for n in range(5):
            self.assertEqual(self.call("POST", f"/v1/tasks/{task}/messages", phone=phone, body={
                "requestId": str(uuid4()), "kind": "guidance", "text": f"{text} {n}",
            }).status, 202)
        detail = self.call("GET", f"/v1/tasks/{task}", phone=phone).body
        seen = []
        after = 0
        while True:
            page = self.call("GET", f"{path}?after={after}&limit=2", phone=phone).body
            seen.extend(page["items"])
            after = page["nextCursor"]
            if not page["hasMore"]:
                break
        self.assertEqual([event["seq"] for event in seen], list(range(1, detail["lastEventSeq"] + 1)))
        self.assertEqual([event["data"]["text"] for event in seen[2:]], [f"{text} {n}" for n in range(5)])
        self.assertEqual(self.call("GET", f"{path}?after={after}", phone=phone).body,
                         {"items": [], "nextCursor": after, "hasMore": False})
        for invalid in (after + 1, -1, 2**53):
            self.error(400, "INVALID_CURSOR", self.call("GET", f"{path}?after={invalid}", phone=phone))

    def test_conversation_reads_current_shares_and_binds_cursor_to_device(self):
        owner = self.pair_phone()
        guest = self.pair_phone(grants={self.project.id: (*DEFAULT_PERMISSIONS, "read_shared", "control_shared")})
        path = f"/v1/conversation?projectId={self.project.id}"
        task = self.create(owner, text="查看清运")
        self.error(401, "AUTH_REQUIRED", self.call("GET", path))
        self.assertEqual(self.call("GET", path, phone=guest).body["items"], [])

        coordinator, supervisor = self.coordinator()
        coordinator.tick()
        claim, _ = next(iter(coordinator._claims.values()))
        self.store.record_progress(claim, "正在查阅清运记录。")
        supervisor.exit(json.dumps({
            "outcome": "needs_input", "summary": "请确认。", "question": "要查今天吗？", "choices": ["今天"],
        }).encode())
        coordinator.tick()

        self.api.access.set_share(task, guest.id, "read")
        view = self.call("GET", path, phone=guest).body
        self.assertEqual(view["deviceId"], guest.id)
        self.assertEqual([item["type"] for item in view["items"]], ["decision_opened", "progress", "prompt"])
        self.assertEqual(view["items"][1]["data"]["summary"], "正在查阅清运记录。")
        self.assertNotIn("requestId", view["items"][2])
        self.assertIn("requestId", self.call("GET", path, phone=owner).body["items"][2])
        self.assertEqual((view["questions"], view["stoppable"]), ([], []))
        self.api.access.set_share(task, guest.id, "control")
        view = self.call("GET", path, phone=guest).body
        self.assertEqual(view["questions"], view["items"][:1])
        self.assertEqual([item["id"] for item in view["stoppable"]], [task])

        for number in range(50):
            self.store.add_message(device_id=owner.id, request_id=str(uuid4()), task_id=task,
                                   text=f"补充 {number}", authorize=lambda *_: None)
        view = self.call("GET", path, phone=guest).body
        self.assertEqual(len(view["items"]), 50)
        self.assertEqual(view["questions"][0]["data"]["question"], "要查今天吗？")
        continuation = f"{path}&cursor={view['nextCursor']}"
        self.error(400, "INVALID_CURSOR", self.call("GET", continuation, phone=owner))
        self.assertEqual(len(self.call("GET", continuation, phone=guest).body["items"]), 3)
        self.api.access.set_share(task, guest.id, None)
        self.assertEqual(self.call("GET", continuation, phone=guest).body["items"], [])
        self.assertEqual(self.call("GET", path, phone=guest).body["questions"], [])

    def test_status_reads_use_cached_projections_without_starting_a_cli(self):
        phone = self.pair_phone()
        task = self.create(phone)
        hidden = self.store.register_project(replace(self.config, name="Hidden project", adapters=("codex",)))
        self.store.set_project_enabled(self.project.id, False)
        self.api.projections.record_readiness("unavailable", {
            self.project.id: AgentReadiness("claude_code", "needs_login", "AGENT_AUTH_REQUIRED"),
            hidden.id: AgentReadiness("codex", "ready"),
        })
        with patch("subprocess.Popen", side_effect=AssertionError("Status read tried to run a command")) as start:
            reachable = self.call("GET", "/v1/health", phone=phone)
            self.assertEqual(reachable.status, 200)
            self.assertTrue(reachable.body["canAccept"])
            self.assertEqual(reachable.body["coordinator"], "unavailable")
            self.assertEqual([row["projectId"] for row in reachable.body["projects"]], [self.project.id])
            self.assertEqual(reachable.body["projects"][0]["agentState"], "needs_login")
            projects = self.call("GET", "/v1/projects", phone=phone).body["items"]
            self.assertFalse(projects[0]["enabled"])
            for path in ("/v1/session", "/v1/tasks", f"/v1/tasks/{task}", f"/v1/tasks/{task}/events"):
                self.assertEqual(self.call("GET", path, phone=phone).status, 200)
            self.now_ms += 60_000
            stale = self.call("GET", "/v1/health", phone=phone).body
            self.assertEqual(stale["checkedAt"], reachable.body["checkedAt"])
            self.assertEqual(stale["coordinator"], "unknown")
            self.assertEqual(stale["projects"][0]["agentState"], "unknown")
            self.assertIsNone(stale["projects"][0]["reasonCode"])
            self.api.projections.set_intake(False)
            self.assertFalse(self.call("GET", "/v1/health", phone=phone).body["canAccept"])
            start.assert_not_called()

    def test_network_warning_survives_stale_health_and_later_strict_configuration(self):
        self._check_network_warning("claude_code")

    def test_codex_network_warning_survives_stale_health_and_later_strict_configuration(self):
        self.project = self.store.register_project(
            replace(self.project.config, adapters=("codex",)), project_id=self.project.id,
        )
        self._check_network_warning("codex")

    def _check_network_warning(self, agent):
        phone = self.pair_phone()
        task = self.create(phone)
        self.api.projections.record_readiness("ready", {
            self.project.id: AgentReadiness(agent, "ready", network_mode="standard"),
        })
        self.now_ms += 60_000
        health = self.call("GET", "/v1/health", phone=phone).body["projects"][0]
        self.assertEqual(health["agentState"], "unknown")
        for view in (
            health, self.call("GET", "/v1/tasks", phone=phone).body["items"][0],
            self.call("GET", f"/v1/tasks/{task}", phone=phone).body,
        ):
            self.assertEqual(view["networkMode"], "standard")
            self.assertIn("Network unrestricted", view["networkNotice"])

        claim = self.store.claim_next(owner_id="fixture", ready_projects={self.project.id}, lease_seconds=60)
        claim = self.store.mark_launch_possible(claim, network_mode="standard")
        self.store.settle_scope(claim, empty=True, reason="ADAPTER_ERROR", terminal_state="failed")
        self.api.projections.record_readiness("ready", {
            self.project.id: AgentReadiness(agent, "ready", network_mode="strict"),
        })
        health = self.call("GET", "/v1/health", phone=phone).body["projects"][0]
        self.assertEqual(health["networkMode"], "strict")
        self.assertNotIn("networkNotice", health)
        history = self.call("GET", f"/v1/tasks/{task}", phone=phone).body
        self.assertEqual(history["networkMode"], "standard")
        self.assertIn("Network unrestricted", history["networkNotice"])

    def test_intake_unavailable_baseline_and_retry_safety(self):
        phone = self.pair_phone()
        body = self.create_body()
        receipt = self.call("POST", "/v1/tasks", phone=phone, body=body)
        task = receipt.body["taskId"]
        self.api.projections.set_intake(False)
        self.assertEqual(self.call("POST", "/v1/tasks", phone=phone, body=body), receipt)
        unavailable = self.error(503, "INTAKE_UNAVAILABLE", self.call(
            "POST", "/v1/tasks", phone=phone, body=self.create_body(),
        ))
        self.assertIn(b"retry-after", unavailable.headers)
        self.api.projections.set_intake(True)
        git(Path(self.config.repository), "update-ref", "-d", self.config.baseline_ref)
        self.error(503, "BASELINE_UNAVAILABLE", self.call(
            "POST", "/v1/tasks", phone=phone, body=self.create_body(),
        ))

        claim = self.store.claim_next(owner_id="fixture", ready_projects={self.project.id}, lease_seconds=30)
        claim = self.store.mark_launch_possible(claim)
        self.store.record_interruption(claim)
        body = {"requestId": str(uuid4())}
        path = f"/v1/tasks/{task}"
        self.assertFalse(self.call("GET", path, phone=phone).body["canRetry"])
        self.error(409, "RETRY_UNSAFE", self.call("POST", f"{path}/retry", phone=phone, body=body))
        self.store.settle_scope(claim, empty=True)
        self.store.set_project_enabled(self.project.id, False)
        self.error(409, "PROJECT_DISABLED", self.call("POST", f"{path}/retry", phone=phone, body=body))
        self.store.set_project_enabled(self.project.id, True)
        self.assertTrue(self.call("GET", path, phone=phone).body["canRetry"])
        self.assertEqual(self.call("POST", f"{path}/retry", phone=phone, body=body).status, 202)

    def test_http_bounds_duplicate_json_invalid_unicode_and_slow_bodies(self):
        self.api = self.open_api(limits=Limits(body_bytes=32 * 1024, body_seconds=.025))
        phone = self.pair_phone()
        for raw in (b"[]", b"{}", b'{"requestId":"one","requestId":"two"}',
                    b'{"requestId":NaN}', b'{"text":"\xff"}'):
            self.error(400, "INVALID_REQUEST", self.call("POST", "/v1/tasks", phone=phone, raw=raw))
        for fields in ({"extra": True}, {"text": "\ud800"}, {"text": "  "}, {"text": "é" * 8193}):
            raw = json.dumps(self.create_body(**fields), ensure_ascii="text" in fields and
                             fields["text"] == "\ud800").encode("utf-8")
            self.error(400, "INVALID_REQUEST", self.call("POST", "/v1/tasks", phone=phone, raw=raw))
        self.assertEqual(self.call("POST", "/v1/tasks", phone=phone,
                                   body=self.create_body(text="é" * 8192)).status, 202)
        base = [(b"host", b"phone.example.test"), (b"origin", ORIGIN.encode())]
        self.error(415, "UNSUPPORTED_MEDIA_TYPE", self.call(
            "POST", "/v1/tasks", phone=phone, body=self.create_body(), headers=base + [
                (b"content-type", b"text/plain"),
            ],
        ))
        json_headers = [*base, (b"content-type", b"application/json; charset=utf-8")]
        self.error(413, "REQUEST_TOO_LARGE", self.call(
            "POST", "/v1/tasks", phone=phone, headers=json_headers + [(b"content-length", b"32769")],
            chunks=[],
        ))
        self.error(413, "REQUEST_TOO_LARGE", self.call(
            "POST", "/v1/tasks", phone=phone, headers=json_headers, chunks=[b" " * 32768, b" "],
        ))
        timeout = self.error(400, "INVALID_REQUEST", self.call(
            "POST", "/v1/tasks", phone=phone, headers=json_headers, chunks=[b"{"], stall=True,
        ))
        self.assertEqual(timeout.headers[b"connection"], b"close")
        self.error(400, "INVALID_REQUEST", self.call("GET", "/v1/tasks?limit=101", phone=phone))
        method = self.error(405, "METHOD_NOT_ALLOWED", self.call("DELETE", "/v1/tasks", phone=phone))
        self.assertEqual(method.headers[b"allow"], b"GET, POST")

    def test_pairing_and_authenticated_polling_are_rate_limited(self):
        self.api = self.open_api(limits=Limits(pairing_per_minute=2, reads_per_minute=2))
        clock = [1]
        self.api.budget = RequestBudget(self.api.limits, clock=lambda: clock[0])
        phone = self.pair_phone()
        claim = self.claim_body()
        self.assertEqual(self.call("POST", "/v1/pair", body=claim).status, 202)
        limited = self.error(429, "RATE_LIMITED", self.call("POST", "/v1/pair", body=claim))
        self.assertEqual(limited.headers[b"retry-after"], b"59")
        self.error(409, "PAIR_APPROVAL_PENDING", self.complete(claim))
        self.error(429, "RATE_LIMITED", self.complete(claim))
        self.assertEqual(self.call("GET", "/v1/health", phone=phone).status, 200)
        self.error(429, "RATE_LIMITED", self.call("GET", "/v1/projects", phone=phone))
        clock[0] = 60
        self.assertEqual(self.call("GET", "/v1/projects", phone=phone).status, 200)
        self.assertEqual(self.call("POST", "/v1/pair", body=claim).status, 202)

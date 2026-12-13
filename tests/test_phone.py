"""Phone browser checks against the packaged ASGI app and a synthetic Git repository."""

from contextlib import contextmanager
from dataclasses import replace
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
from urllib.request import Request, urlopen
from unittest.mock import patch
from uuid import uuid4
import json
import os
import re
import runpy
import secrets
import shutil
import socket
import ssl
import subprocess
import sys
import tarfile
import time
import unittest

import uvicorn

try:
    from playwright.sync_api import expect, sync_playwright
except ModuleNotFoundError:
    sync_playwright = None

from agentset_mobile._access import DEFAULT_PERMISSIONS
from agentset_mobile._claude import ClaudeCodeAdapter
from agentset_mobile._codex import CodexAdapter
from agentset_mobile._inference import InferenceProfile
from agentset_mobile._projections import AgentReadiness
from agentset_mobile.app import PrivateAPI
from agentset_mobile.coordinator import Adapter, Coordinator
from agentset_mobile.store import ProjectConfig, Store
from test_claude import ClaudeScopeFixture
from test_codex import CodexScopeFixture
from test_coordinator import ScopeDouble, git


def browser_fixture_directory():
    # Keep the real SQLite and Git operations while isolating their sync latency
    # from the host disk. The backend tests also exercise regular disk storage.
    memory = Path("/dev/shm")
    parent = memory if memory.is_dir() and os.access(memory, os.W_OK) else None
    return TemporaryDirectory(dir=parent)


@contextmanager
def phone_fixture(root, pairing_trace=None, shell_overrides=None):
    repo = root / "repository"
    repo.mkdir()
    git(repo, "init", "--initial-branch=main", "--template=")
    git(repo, "commit", "--allow-empty", "-m", "Initial fixture")
    key, cert = root / "key.pem", root / "cert.pem"
    subprocess.run([
        "openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
        "-subj", "/CN=localhost", "-addext", "subjectAltName=DNS:localhost",
        "-keyout", str(key), "-out", str(cert),
    ], check=True, capture_output=True)
    store = Store(root / "service.sqlite3")
    project = store.register_project(ProjectConfig(
        "日常事务", str(repo), "refs/heads/main", ("claude_code",), 300, 1024 * 1024, 300,
    ))
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        origin = f"https://localhost:{sock.getsockname()[1]}"
        app = PrivateAPI(store, origin=origin, host_label="Example host")
        app.projections.record_readiness("ready", {
            project.id: AgentReadiness("claude_code", "ready", network_mode="standard"),
        })
        async def traced_app(scope, receive, send):
            path = scope["path"]
            if shell_overrides is not None and path in shell_overrides:
                status, media_type, body = shell_overrides[path]
                await send({"type": "http.response.start", "status": status, "headers": [
                    (b"content-type", media_type), (b"cache-control", b"no-store"),
                ]})
                await send({"type": "http.response.body", "body": body})
                return
            if pairing_trace is None or path not in {"/v1/pair", "/v1/pair/complete", "/v1/session", "/v1/projects"}:
                await app(scope, receive, send)
                return
            route = (scope["method"], path)
            started = time.monotonic()
            pairing_trace.append((*route, "request"))

            async def tracked_send(message):
                if message["type"] == "http.response.start":
                    pairing_trace.append((*route, message["status"], round(time.monotonic() - started, 3)))
                await send(message)

            await app(scope, receive, tracked_send)

        config = uvicorn.Config(traced_app, http="h11", ws="none", lifespan="off", proxy_headers=False,
                                log_level="critical", ssl_certfile=str(cert), ssl_keyfile=str(key))
        server = uvicorn.Server(config)
        worker = Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
        worker.start()
        try:
            deadline = time.monotonic() + 10
            while not server.started and worker.is_alive() and time.monotonic() < deadline:
                time.sleep(0.01)
            if not server.started:
                raise RuntimeError("Phone fixture failed to bind.")
            yield origin, app, project
        finally:
            server.should_exit = True
            worker.join(timeout=10)


FAKE_SPEECH = """
window.SpeechRecognition = class {
  start() {}
  stop() {
    this.onresult({results: [Object.assign([{transcript: '语音草稿 🧪'}], {isFinal: true})]});
    this.onend();
  }
  abort() {}
};
"""

LEGACY_REVISION = "30889f65ecb2d648cceda9680bb8f6a7f7be4a94"


def _legacy_revision_available():
    repo = Path(__file__).resolve().parents[1]
    return subprocess.run(
        ["git", "cat-file", "-e", f"{LEGACY_REVISION}^{{commit}}"],
        cwd=repo,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    ).returncode == 0


def legacy_shell(directory):
    revision = LEGACY_REVISION
    repo = Path(__file__).resolve().parents[1]
    archive = subprocess.check_output(
        ["git", "archive", revision, "src/agentset_mobile/_phone.py", "src/agentset_mobile/phone"],
        cwd=repo,
    )
    with tarfile.open(fileobj=BytesIO(archive)) as release:
        release.extractall(directory, filter="data")
    package = directory / "src" / "agentset_mobile"
    render = runpy.run_path(str(package / "_phone.py"))["_shell"]
    with patch.dict(render.__wrapped__.__globals__, {"files": lambda _: package}):
        return {route: (200, media_type, body) for route, (body, media_type) in render().items()}


OUTBOX = """
async () => {
  const db = await import(new URL('outbox.js', document.querySelector('link[rel=stylesheet]').href));
  const active = await db.identity();
  return db.queueFor(active.scope);
}
"""


@unittest.skipUnless(sync_playwright, "install Playwright and Chromium to run phone browser tests")
class PhoneTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        # The Playwright driver creates Chromium's profile and transport files
        # in its temp directory. Keep those on the fixture filesystem too.
        runtime = cls.enterClassContext(browser_fixture_directory())
        with patch.dict(os.environ, {"TMPDIR": runtime}):
            playwright = cls.enterClassContext(sync_playwright())
        executable = os.environ.get("AGENTSET_TEST_CHROMIUM")
        cls.browser = playwright.chromium.launch(
            executable_path=executable, args=["--ignore-certificate-errors"],
        )
        cls.addClassCleanup(cls.browser.close)

    def setUp(self):
        root = self.root = Path(self.enterContext(browser_fixture_directory()))
        self.pairing_trace = []
        self.shell_overrides = {}
        self.origin, self.api, self.project = self.enterContext(
            phone_fixture(root, self.pairing_trace, self.shell_overrides),
        )
        self.context = self.browser.new_context(
            viewport={"width": 390, "height": 844}, device_scale_factor=3, is_mobile=True,
            has_touch=True, ignore_https_errors=True,
        )
        self.addCleanup(self.context.close)
        self.context.set_default_timeout(12000)
        self.page = self.context.new_page()
        self.js_errors = []
        self.pair_console = []
        self.pair_network = []
        self.context.on("weberror", lambda error: self.js_errors.append(str(error.error)))
        self.context.on("console", lambda message: self.pair_console.append(message.text)
                        if message.type == "error" else None)
        self.context.on("request", lambda request: self.track_pairing_request(request, "request"))
        self.context.on("requestfailed", lambda request: self.track_pairing_request(request, request.failure))
        self.context.on("response", lambda response: self.track_pairing_request(response.request, response.status))

    def tearDown(self):
        self.assertEqual(self.js_errors, [])

    def track_pairing_request(self, request, event):
        path = request.url.removeprefix(self.origin)
        if path in {"/v1/pair", "/v1/pair/complete", "/v1/session", "/v1/projects"}:
            self.pair_network.append((request.method, path, event))

    def pairing_failure(self, page):
        view = page.evaluate("""() => ({
          visible: ['work', 'pair', 'pairPending', 'switchDevice', 'draft']
            .filter(id => document.getElementById(id).getClientRects().length),
          finishDisabled: document.getElementById('finishPair').disabled,
          connection: document.getElementById('connection').textContent,
          error: document.getElementById('pairError').textContent,
          foreground: !document.hidden,
          online: navigator.onLine
        })""")
        print("Pairing diagnostics:", {
            "fixtureInMemory": self.root.parent == Path("/dev/shm"),
            "view": view,
            "console": self.pair_console,
            "pageErrors": self.js_errors,
            "browser": self.pair_network,
            "server": self.pairing_trace,
        }, flush=True)

    def pending(self, page=None):
        return (page or self.page).evaluate(OUTBOX)["pending"]

    def pair(self, page=None, reclaim=None, replacement=False, permissions=DEFAULT_PERMISSIONS,
             projects=None, check_pending=False):
        page = page or self.page
        page.goto(self.origin)
        expect(page.locator("#pair")).to_be_visible()
        grants = {project.id: permissions for project in (projects or (self.project,))}
        invite = self.api.access.issue_invite(grants, reclaim_device_id=reclaim)
        page.locator("#deviceLabel").fill("Example phone")
        page.locator("#code").fill(invite)
        page.locator("#pairForm button").click()
        expect(page.locator("#pairingId")).to_have_text(re.compile(r"[a-f0-9-]{36}"))
        if check_pending:
            page.locator("#finishPair").click()
            expect(page.locator("#pairError")).to_have_text("仍在等待管理员批准。")
        claim = self.api.access.pending()[0]
        self.api.access.approve(claim["pairingId"])
        page.locator("#finishPair").click()
        if replacement:
            expect(page.locator("#switchDevice")).to_be_visible()
            page.locator("#switchDevice").click()
        try:
            expect(page.locator("#draft")).to_be_visible()
            expect(page.locator("#pair")).to_be_hidden()
        except AssertionError:
            self.pairing_failure(page)
            raise
        page.evaluate("""async () => {
          if (!navigator.serviceWorker.controller) {
            await new Promise((resolve, reject) => {
              const timeout = setTimeout(() => reject(Error('Missing shell cache controller')), 10000);
              navigator.serviceWorker.addEventListener('controllerchange', () => {
                clearTimeout(timeout);
                resolve();
              }, {once: true});
            });
          }
        }""")
        return page.evaluate("fetch('/v1/session').then(response => response.json())")["deviceId"]

    def refresh(self, page=None):
        page = page or self.page
        with page.expect_response(lambda response: "/v1/conversation?" in response.url
                                  and "&cursor=" not in response.url) as result:
            page.evaluate("window.dispatchEvent(new Event('focus'))")
        self.assertEqual(result.value.status, 200)

    def wait_for_local(self, page, expression, value, timeout):
        self.assertTrue(page.evaluate(f"""async ({{value, timeout}}) => {{
          const check = {expression};
          const until = performance.now() + timeout;
          do {{
            if (await check(value)) return true;
            await new Promise(resolve => setTimeout(resolve, 50));
          }} while (performance.now() < until);
          return false;
        }}""", {"value": value, "timeout": timeout}))

    def wait_for_receipts(self, count, page=None, timeout=12000):
        self.wait_for_local(page or self.page, f"async count => (await ({OUTBOX})()).received.length === count",
                            count, timeout)

    def wait_for_saved_draft(self, text, page=None):
        self.wait_for_local(page or self.page, """async text => {
          const db = await import(new URL('outbox.js', document.querySelector('link[rel=stylesheet]').href));
          const {scope} = await db.identity();
          return (await db.draftsFor(scope)).some(draft => draft.text === text);
        }""", text, 5000)

    def forward_post(self, intercepted):
        # Keep the commit on the real HTTPS fixture while holding the browser's
        # acknowledgment independently of Playwright's route transport.
        headers = intercepted.all_headers()
        request = Request(intercepted.url, data=intercepted.post_data_buffer, headers={
            name: headers[name] for name in ("content-type", "origin", "cookie", "x-csrf-token")
        }, method="POST")
        context = ssl.create_default_context(cafile=self.root / "cert.pem")
        with urlopen(request, context=context, timeout=5) as response:
            self.assertEqual(response.status, 202)
            return json.load(response)

    def restore_draft(self, page, text):
        page.locator("#menu").click()
        page.locator("#restoreDrafts").click()
        page.locator("#draftChoices").get_by_role("button", name=text, exact=True).click()

    def submit(self, page, text):
        page.locator("#draft").fill(text)
        expect(page.locator("#draft")).to_have_value(text)
        page.locator("#send").click()
        expect(page.locator("#draft")).to_have_value("")

    @unittest.skipUnless(
        _legacy_revision_available(),
        "the legacy upgrade fixture needs the historical release commit, which a fresh export does not contain",
    )
    def test_upgrade_with_missing_legacy_app_preserves_pairing_and_pending_send(self):
        legacy = legacy_shell(self.root / "legacy")
        self.shell_overrides.update(legacy)
        device = self.pair()
        expect(self.page).to_have_title("Agentset Mobile · 任务")
        self.context.set_offline(True)
        self.submit(self.page, "升级前尚未发送 🧪")
        pending, = self.pending()
        cached = self.page.evaluate("""async () => {
          const [name] = await caches.keys();
          const cache = await caches.open(name);
          if (!await cache.delete('/app.js')) throw Error('Legacy app was absent from the cache');
          return (await cache.keys()).map(request => new URL(request.url).pathname).sort();
        }""")
        self.assertEqual(cached, ["/", "/migration.js", "/outbox.js", "/style.css", "/voice.js"])

        # Switch the same HTTPS origin to the new release while holding the old
        # Worker in place for this navigation, before it discovers the update.
        self.shell_overrides.clear()
        self.shell_overrides["/service-worker.js"] = legacy["/service-worker.js"]
        self.context.route("**/v1/tasks", lambda route: (
            route.abort() if route.request.method == "POST" else route.continue_()
        ))
        self.context.set_offline(False)
        with self.page.expect_response(lambda response: response.url == self.origin + "/app.js") as script:
            document = self.page.reload()
        self.assertTrue(document.from_service_worker)
        expect(self.page).to_have_title("Agentset Mobile · 任务")
        self.assertIn("showShellReload", script.value.text())
        prompt = self.page.get_by_role("dialog", name="页面需要更新")
        expect(prompt).to_contain_text("页面资源不完整，请重新加载。")
        expect(self.page.locator("#pair")).to_be_hidden()

        self.shell_overrides.clear()
        prompt.get_by_role("link", name="重新加载").click()
        expect(self.page).to_have_title("对话")
        expect(self.page.locator("#work")).to_be_visible()
        expect(self.page.locator("#pair")).to_be_hidden()
        self.assertEqual(self.page.url, self.origin + "/")
        self.assertEqual(self.page.evaluate("fetch('/v1/session').then(r => r.json())")["deviceId"], device)
        kept, = self.pending()
        self.assertEqual((kept["requestId"], kept["body"]), (pending["requestId"], pending["body"]))
        expect(self.page.locator("#thread")).to_contain_text(pending["body"]["text"])
        asset_paths = self.page.evaluate(r"""() => performance.getEntriesByType('resource')
          .map(entry => new URL(entry.name).pathname).filter(path => /\.(js|css)$/.test(path))""")
        self.assertEqual({path.rsplit("/", 1)[-1] for path in asset_paths},
                         {"app.js", "style.css", "outbox.js", "migration.js", "voice.js"})
        release, = {path.rsplit("/", 1)[0] for path in asset_paths}
        self.assertRegex(release, r"^/_phone/[a-f0-9]{64}$")

    def test_missing_versioned_module_offers_reload_into_a_complete_shell(self):
        self.pair()
        asset = self.page.evaluate("""() =>
          new URL('voice.js', document.querySelector('script[type=module]').src).pathname""")
        stale_asset = re.sub(r"/[a-f0-9]{64}/", "/" + "0" * 64 + "/", asset)
        self.assertEqual(self.context.request.get(self.origin + stale_asset).status, 404)
        self.assertTrue(self.page.evaluate("""async asset => {
          const [name] = await caches.keys();
          return (await caches.open(name)).delete(asset);
        }""", asset))
        self.shell_overrides[asset] = (404, b"text/plain", b"")
        with self.page.expect_response(lambda response: response.url == self.origin + asset) as missing:
            self.page.reload()
        self.assertEqual(missing.value.status, 404)
        self.assertTrue(missing.value.from_service_worker)
        prompt = self.page.get_by_role("dialog", name="页面需要更新")
        expect(prompt).to_be_visible()
        expect(self.page.locator("#work")).to_be_hidden()
        self.shell_overrides.clear()
        prompt.get_by_role("link", name="重新加载").click()
        expect(self.page.locator("#work")).to_be_visible()

    def test_two_offline_tabs_reopen_and_replay_after_commit_without_cross_acknowledgment(self):
        self.page.add_init_script(FAKE_SPEECH)
        self.pair()
        second = self.context.new_page()
        second.goto(self.origin)
        expect(second.locator("#draft")).to_be_visible()
        self.page.bring_to_front()
        self.page.locator("#mic").click()
        expect(self.page.locator("#consent")).to_be_visible()
        self.page.locator("#agree").click()
        expect(self.page.locator("#mic")).to_have_attribute("aria-pressed", "true")
        self.page.locator("#mic").click()
        expect(self.page.locator("#draft")).to_have_value("语音草稿 🧪")
        self.assertEqual(self.pending(), [])
        self.context.set_offline(True)
        self.submit(self.page, "语音编辑 café 🧪")
        self.submit(second, "第二页的任务 🌙")
        operations = self.pending()
        self.assertEqual([row["body"]["text"] for row in operations], ["语音编辑 café 🧪", "第二页的任务 🌙"])
        for page in (self.page, second):
            page.reload()
            expect(page.locator("#thread .mine")).to_have_count(2)
            self.assertEqual(self.pending(page), operations)

        lost = []
        request_ids = []

        def before_delivery(route):
            if route.request.method != "POST":
                route.continue_()
                return
            request_ids.append(route.request.post_data_json["requestId"])
            if not lost:
                lost.append(self.forward_post(route.request))
                route.abort()
            else:
                route.continue_()

        self.context.route("**/v1/tasks", before_delivery)
        second.bring_to_front()
        self.context.set_offline(False)
        self.wait_for_receipts(2, second, timeout=35000)
        expect(second.locator("#thread .mine")).to_have_text(["语音编辑 café 🧪", "第二页的任务 🌙"])
        expected_ids = [row["requestId"] for row in operations]
        self.assertEqual(request_ids, [expected_ids[0], *expected_ids])
        self.assertEqual(second.evaluate(OUTBOX)["received"][-1]["receipt"], lost[0])
        tasks = second.evaluate("fetch('/v1/tasks').then(r => r.json())")["items"]
        self.assertEqual([task["text"] for task in tasks], ["第二页的任务 🌙", "语音编辑 café 🧪"])
        self.assertEqual(self.pending(second), [])
        cached = second.evaluate("caches.keys().then(keys => caches.open(keys[0])).then(c => c.keys())"
                                 ".then(requests => requests.map(r => new URL(r.url).pathname).sort())")
        release, = {path.rsplit("/", 1)[0] for path in cached}
        self.assertRegex(release, r"^/_phone/[a-f0-9]{64}$")
        self.assertEqual([path.rsplit("/", 1)[-1] for path in cached],
                         ["app.js", "index.html", "migration.js", "outbox.js", "style.css", "voice.js"])

    def test_sender_takeover_fences_late_writer_and_keeps_other_entries(self):
        self.pair()
        self.context.set_offline(True)
        self.submit(self.page, "保留编号")
        self.submit(self.page, "另一条任务")
        first, second = self.pending()
        other = self.context.new_page()
        other.goto(self.origin)
        self.page.evaluate("""async (entry) => {
          const db = await import(new URL('outbox.js', document.querySelector('link[rel=stylesheet]').href));
          if (!await db.acquire(entry.scope, 'old')) throw Error('missing lease');
          if (!await db.claim(entry.scope, 'old', entry.requestId)) throw Error('missing claim');
        }""", first)
        other.evaluate("""async (entry) => {
          const db = await import(new URL('outbox.js', document.querySelector('link[rel=stylesheet]').href));
          if (await db.acquire(entry.scope, 'new')) throw Error('lease stolen early');
        }""", first)
        other.clock.install()
        other.clock.fast_forward(13000)
        other.evaluate("""async (entry) => {
          const db = await import(new URL('outbox.js', document.querySelector('link[rel=stylesheet]').href));
          if (!await db.acquire(entry.scope, 'new')) throw Error('takeover failed');
        }""", first)
        self.assertIsNone(self.page.evaluate("""async (entry) => {
          const db = await import(new URL('outbox.js', document.querySelector('link[rel=stylesheet]').href));
          return db.settle(entry.scope, 'old', entry.requestId, {receipt: {taskId: 'stale'}});
        }""", first))
        retained = self.pending(other)
        self.assertEqual([row["requestId"] for row in retained], [first["requestId"], second["requestId"]])
        self.assertTrue(retained[0]["attempted"])
        self.assertFalse(retained[1].get("attempted", False))
        self.page.close()
        other.evaluate("""async (entry) => (await import(new URL('outbox.js', document.querySelector('link[rel=stylesheet]').href))).release(entry.scope, 'new')""", first)
        self.context.set_offline(False)
        self.wait_for_receipts(2, other)

    def test_late_network_response_cannot_acknowledge_after_foreground_takeover(self):
        self.pair()
        first = self.page
        self.context.set_offline(True)
        self.submit(first, "接管中的任务 🧪")
        self.submit(first, "只确认对应操作")
        original, independent = self.pending()
        original_id = original["requestId"]

        def hold_receipt(page):
            held = []

            def route_task(route):
                if route.request.method == "POST" and route.request.post_data_json["requestId"] == original_id:
                    response = self.forward_post(route.request)
                    held.append((route, response))
                else:
                    route.continue_()

            page.route("**/v1/tasks", route_task)
            return held

        def await_held(page, held):
            deadline = time.monotonic() + 5
            while not held and time.monotonic() < deadline:
                page.wait_for_timeout(20)
            self.assertEqual(len(held), 1)
            return held[0]

        # Observe the old tab's real acknowledgment transaction after unblocking
        # its response. The test never calls the lease or acknowledgment code.
        first.evaluate("""() => {
          const transaction = IDBDatabase.prototype.transaction;
          window.lateSettlement = new Promise(resolve => {
            IDBDatabase.prototype.transaction = function(...args) {
              const result = Reflect.apply(transaction, this, args);
              if (args[1] === 'readwrite' && args[0].includes('receipts') && args[0].includes('leases')) {
                result.addEventListener('complete', () => resolve(true), {once: true});
              }
              return result;
            };
          });
        }""")
        blocked_first = hold_receipt(first)
        self.context.set_offline(False)
        old_route, original_receipt = await_held(first, blocked_first)

        second = self.context.new_page()
        self.addCleanup(second.close)
        # Advance this tab's clock past the old lease without waiting out the
        # HTTP timeout. Its normal foreground sender must replay the same UUID.
        second.add_init_script("const realNow = Date.now; Date.now = () => realNow() + 13000;")
        blocked_second = hold_receipt(second)
        second.goto(self.origin)
        second.bring_to_front()
        new_route, replay = await_held(second, blocked_second)
        self.assertEqual(replay, original_receipt)
        held_state = second.evaluate(OUTBOX)
        self.assertEqual([row["requestId"] for row in held_state["pending"]],
                         [original_id, independent["requestId"]])
        self.assertEqual(held_state["received"], [])

        old_route.fulfill(status=202, json=original_receipt)
        self.assertTrue(first.evaluate("""() => Promise.race([window.lateSettlement,
          new Promise(resolve => setTimeout(() => resolve(false), 2000))])"""))
        self.assertEqual(second.evaluate(OUTBOX), held_state)

        new_route.fulfill(status=202, json=replay)
        self.wait_for_receipts(2, second)
        receipts = {entry["requestId"]: entry["receipt"] for entry in second.evaluate(OUTBOX)["received"]}
        self.assertEqual(receipts[original_id], original_receipt)
        self.assertEqual(set(receipts), {original_id, independent["requestId"]})
        self.assertNotEqual(receipts[original_id]["taskId"], receipts[independent["requestId"]]["taskId"])
        self.assertEqual(self.pending(second), [])
        tasks = second.evaluate("fetch('/v1/tasks').then(response => response.json())")["items"]
        self.assertEqual({task["taskId"]: task["text"] for task in tasks}, {
            receipts[original_id]["taskId"]: original["body"]["text"],
            receipts[independent["requestId"]]["taskId"]: independent["body"]["text"],
        })

    def test_saved_draft_can_be_found_in_a_fresh_tab_by_the_same_device(self):
        device = self.pair()
        draft = "关闭标签前保存的草稿 🧪"
        self.page.locator("#draft").fill(draft)
        self.wait_for_saved_draft(draft)
        self.page.close()

        fresh = self.context.new_page()
        fresh.goto(self.origin)
        expect(fresh.locator("#draft")).to_have_value("")
        self.restore_draft(fresh, draft)
        expect(fresh.locator("#draft")).to_have_value(draft)
        self.assertEqual(self.pending(fresh), [])

        self.context.clear_cookies()
        fresh.reload()
        expect(fresh.locator("#pair")).to_be_visible()
        self.assertNotEqual(self.pair(fresh, replacement=True), device)
        fresh.locator("#menu").click()
        expect(fresh.locator("#restoreDrafts")).to_be_hidden()
        expect(fresh.locator("#draft")).to_have_value("")

    def test_storage_quota_failure_keeps_draft_and_typed_fallback(self):
        self.page.add_init_script("delete window.SpeechRecognition; delete window.webkitSpeechRecognition;")
        self.pair()
        self.page.locator("#mic").click()
        expect(self.page.locator("#error")).to_have_text("语音暂不可用，可用键盘听写。")
        self.context.set_offline(True)
        self.page.evaluate("""() => {
          const add = IDBObjectStore.prototype.add;
          IDBObjectStore.prototype.add = function(...args) {
            if (this.name === 'operations') throw new DOMException('Fixture full', 'QuotaExceededError');
            return add.apply(this, args);
          };
        }""")
        draft = "保存草稿 ♫"
        self.page.locator("#draft").fill(draft)
        self.wait_for_saved_draft(draft)
        self.page.locator("#send").click()
        expect(self.page.locator("#error")).to_contain_text("存储空间不足")
        expect(self.page.locator("#draft")).to_have_value(draft)
        self.assertEqual(self.pending(), [])
        self.page.reload()
        expect(self.page.locator("#draft")).to_have_value(draft)
        self.page.locator("#send").click()
        expect(self.page.locator("#draft")).to_have_value("")
        self.assertEqual(self.pending()[0]["body"]["text"], draft)

    def test_voice_failures_leave_composer_ready_to_send(self):
        self.page.add_init_script("""
          window.SpeechRecognition = class {
            constructor() {
              if (window.voiceFailure === 'construct') throw new Error('Fixture constructor failure');
              window.activeRecognition = this;
            }
            start() {
              if (window.voiceFailure === 'start') throw new DOMException('Fixture denial', 'NotAllowedError');
            }
          };
        """)
        self.pair()
        draft = self.page.locator("#draft")
        mic = self.page.locator("#mic")
        send = self.page.locator("#send")
        draft.fill("保留输入 🧪")
        for failure, message in (
            ("construct", "语音识别服务不可用"),
            ("start", "未获得麦克风权限"),
            ("not-allowed", "未获得麦克风权限"),
            ("service-not-allowed", "语音识别服务不可用"),
            ("network", "语音识别服务不可用"),
            ("no-speech", "没有识别到文字"),
            ("empty-end", "没有识别到文字"),
        ):
            with self.subTest(failure=failure):
                self.page.evaluate("failure => { window.voiceFailure = failure; }", failure)
                mic.click()
                if failure == "construct":
                    self.page.locator("#agree").click()
                if failure not in ("construct", "start"):
                    expect(mic).to_have_attribute("aria-pressed", "true")
                    expect(send).to_be_disabled()
                    self.page.evaluate("""failure => {
                      const active = window.activeRecognition;
                      if (failure === 'empty-end') active.onend();
                      else active.onerror({error: failure});
                    }""", failure)
                expect(self.page.locator("#error")).to_contain_text(message)
                expect(mic).to_have_attribute("aria-pressed", "false")
                expect(draft).to_have_value("保留输入 🧪")
                expect(draft).to_be_editable()
                expect(send).to_be_enabled()
                self.page.evaluate("window.activeRecognition?.onend()")
                expect(self.page.locator("#error")).to_contain_text(message)

        mic.click()
        self.page.evaluate("""() => {
          const active = window.activeRecognition;
          active.onresult({results: [Object.assign([{transcript: '识别成功'}], {isFinal: true})]});
          active.onerror({error: 'network'});
        }""")
        expect(draft).to_have_value("保留输入 🧪 识别成功")
        send.click()
        self.wait_for_receipts(1)
        task = self.page.evaluate(OUTBOX)["received"][0]["receipt"]["taskId"]
        self.assertEqual(self.api.store.get_task(task).text, "保留输入 🧪 识别成功")

    def test_reclaim_and_replacement_keep_device_scopes_separate(self):
        device = self.pair()
        self.context.set_offline(True)
        self.submit(self.page, "原设备的本机记录")
        old = self.pending()[0]
        wall_clock = self.api.store._utc_ms
        self.api.store._utc_ms = lambda: wall_clock() + 8 * 24 * 60 * 60 * 1000
        self.context.set_offline(False)
        expect(self.page.locator("#pair")).to_be_visible()
        expect(self.page.locator("#thread")).to_be_empty()
        self.assertEqual(self.pair(reclaim=device), device)
        self.wait_for_receipts(1)
        self.assertEqual(self.page.evaluate(OUTBOX)["received"][0]["requestId"], old["requestId"])
        self.context.set_offline(True)
        self.submit(self.page, "留在原设备")
        self.context.clear_cookies()
        self.context.set_offline(False)
        expect(self.page.locator("#pair")).to_be_visible()
        self.assertNotEqual(self.pair(replacement=True), device)
        self.assertEqual(self.pending(), [])
        self.assertEqual(self.page.evaluate("fetch('/v1/tasks').then(r => r.json())")["items"], [])

    def test_legacy_export_remains_available_off_the_conversation_screen(self):
        self.pair()
        expect(self.page.get_by_text("审阅旧记录", exact=True)).to_have_count(0)
        with browser_fixture_directory() as folder, phone_fixture(Path(folder)) as (old_origin, _, _):
            old_page = self.context.new_page()
            old_page.goto(old_origin + "/migration-export")
            old_page.evaluate("""() => {
              localStorage.setItem('agentset-mobile-v1:' + location.origin + ':example:queue',
                JSON.stringify([{requestId: 'old-request', text: '另一个地址'},
                  {requestId: 'old-receipt', text: '旧回执', savedId: 'found'}]));
            }""")
            with old_page.expect_download() as saved:
                old_page.locator("#export").click()
            packet = json.loads(old_page.locator("#exportText").input_value())
            self.assertEqual(json.loads(Path(saved.value.path()).read_bytes()), packet)
            old_page.close()
        rows = self.page.evaluate("""async packet => {
          const db = await import(new URL('outbox.js', document.querySelector('link[rel=stylesheet]').href));
          const {scope} = await db.identity();
          const {parseLegacy, reviewLegacy} = await import(new URL('migration.js', document.querySelector('link[rel=stylesheet]').href));
          return reviewLegacy(parseLegacy(JSON.stringify(packet)), scope);
        }""", packet)
        self.assertEqual({row["text"]: row["status"] for row in rows},
                         {"另一个地址": "review", "旧回执": "delivered"})
        self.assertEqual(self.pending(), [])

    def test_same_origin_migration_reviews_and_imports_a_record_only_once(self):
        self.page.goto(self.origin + "/migration")
        self.page.locator("#findLegacy").click()
        expect(self.page.locator("#migrationStatus")).to_have_text("请先连接手机，再审阅旧记录。")
        self.pair()
        self.page.evaluate("""() => {
          localStorage.setItem('agentset-mobile-v1:' + location.origin + ':example:queue', JSON.stringify([
            {requestId: 'unsent', text: '尚未送出的旧消息'},
            {requestId: 'received', text: '已经送达的旧消息', savedId: 'old-task'},
            {requestId: 'linked', text: '关联旧任务的消息', parentId: 'old-task'}
          ]));
        }""")
        self.page.goto(self.origin + "/migration")
        self.page.locator("#findLegacy").click()
        expect(self.page.locator("#migrationProject")).to_have_value(self.project.id)
        delivered = self.page.locator("#legacyRows details").filter(has_text="已经送达的旧消息")
        delivered.locator("summary").click()
        delivered.get_by_role("button", name="记录旧回执").click()
        expect(delivered.locator("summary")).to_contain_text("已记录")
        self.assertEqual(self.pending(), [])
        linked = self.page.locator("#legacyRows details").filter(has_text="关联旧任务的消息")
        linked.locator("summary").click()
        expect(linked).to_contain_text("请导出核对后手动撰写")
        expect(linked.locator("button")).to_have_count(0)
        unsent = self.page.locator("#legacyRows details").filter(has_text="尚未送出的旧消息")
        unsent.locator("summary").click()
        self.page.once("dialog", lambda dialog: dialog.accept())
        unsent.get_by_role("button", name="确认未收件并加入待发").click()
        expect(unsent.locator("summary")).to_contain_text("已记录")
        self.page.reload()
        self.page.locator("#findLegacy").click()
        expect(unsent.locator("summary")).to_contain_text("已记录")
        self.assertEqual([item["body"]["text"] for item in self.pending()], ["尚未送出的旧消息"])
        self.page.get_by_role("link", name="返回对话").click()
        self.wait_for_receipts(1)
        expect(self.page.locator("#thread .mine")).to_have_text(["尚未送出的旧消息"])

    def coordinator(self):
        supervisor = ScopeDouble()
        coordinator = Coordinator(
            self.api.store, self.root / "runtime",
            {"claude_code": Adapter((shutil.which("true"),))}, supervisor=supervisor,
        )
        self.addCleanup(coordinator.close)
        return coordinator, supervisor

    def add_task(self, device, text):
        return self.api.store.admit_task(
            device_id=device, request_id=str(uuid4()), project_id=self.project.id, text=text,
            authorize=lambda *_: None,
        ).task_id

    def open_question(self, task_text, question="确认要查今天的吗？", choices=("查今天", "查昨天")):
        device = self.page.evaluate("fetch('/v1/session').then(r => r.json()).then(data => data.deviceId)")
        task = self.add_task(device, task_text)
        coordinator, supervisor = self.coordinator()
        coordinator.tick()
        reply = {"outcome": "needs_input", "summary": "需要确认。", "question": question, "choices": choices}
        supervisor.exit(json.dumps(reply).encode())
        coordinator.tick()
        self.refresh()
        expect(self.page.locator("#thread")).to_contain_text(question)
        return task

    def test_pairing_only_when_needed_and_no_english_network_notice(self):
        self.page.goto(self.origin)
        expect(self.page.locator("#pair")).to_be_visible()
        expect(self.page.locator("#work")).to_be_hidden()
        self.pair(check_pending=True)
        self.refresh()
        expect(self.page.locator("#pair")).to_be_hidden()
        expect(self.page.locator("#project")).to_be_hidden()
        expect(self.page.locator("#work")).to_be_visible()
        expect(self.page.locator("#blocked")).to_be_hidden()
        self.assertNotRegex(self.page.locator("body").inner_text(), r"[A-Za-z]")
        health = self.page.evaluate("fetch('/v1/health').then(response => response.json())")
        self.assertIn("Network unrestricted", health["projects"][0]["networkNotice"])
        self.page.reload()
        expect(self.page.locator("#work")).to_be_visible()
        expect(self.page.locator("#pair")).to_be_hidden()
        self.context.clear_cookies()
        self.page.reload()
        expect(self.page.locator("#pair")).to_be_visible()
        expect(self.page.locator("#work")).to_be_hidden()

    def test_question_is_inline_and_tapping_a_choice_sends_immediately(self):
        self.pair()
        task = self.open_question("垃圾车来了没有？")
        thread = self.page.locator("#thread")
        expect(thread.locator(".mine")).to_have_text(["垃圾车来了没有？"])
        choice = thread.get_by_role("button", name="查今天", exact=True)
        expect(choice).to_be_visible()
        with self.page.expect_response(lambda response: response.url.endswith(f"/{task}/messages")) as answered:
            choice.tap()
        self.assertEqual(answered.value.status, 202)
        self.assertEqual(answered.value.request.post_data_json["text"], "查今天")
        self.assertEqual(answered.value.request.post_data_json["kind"], "answer")
        expect(thread.locator(".mine")).to_have_text(["垃圾车来了没有？", "查今天"])
        expect(choice).to_have_count(0)
        expect(self.page.locator("#draft")).to_have_value("")
        self.assertEqual(self.api.store.get_task(task).state, "queued")

    def test_failed_answer_edit_keeps_original_target_when_another_question_is_open(self):
        device = self.pair()
        original = self.open_question("第一个任务", "第一个问题？", ("旧选项",))
        other = self.open_question("第二个任务", "第二个问题？", ("新选项",))
        decision = self.api.store.get_decision(original).id
        other_decision = self.api.store.get_decision(other).id
        self.context.set_offline(True)
        self.page.get_by_role("button", name="旧选项").tap()
        expect(self.page.locator("#thread .mine").last).to_have_text("旧选项")
        self.api.store.add_message(device_id=device, request_id=str(uuid4()), task_id=original,
                                   kind="answer", text="从另一处回答", decision_id=decision,
                                   authorize=lambda *_: None)
        self.context.set_offline(False)
        expect(self.page.locator("#thread")).to_contain_text("问题已关闭")
        self.page.get_by_role("button", name="再编辑").tap()
        expect(self.page.locator("#draft")).to_have_value("旧选项")
        expect(self.page.locator("#send")).to_be_disabled()
        self.wait_for_saved_draft("旧选项")
        reference = self.page.evaluate("""async () => {
          const db = await import(new URL('outbox.js', document.querySelector('link[rel=stylesheet]').href));
          const active = await db.identity();
          const draft = await db.draftAt(active.scope, sessionStorage.getItem('agentset-draft'));
          return draft.context;
        }""")
        self.assertEqual((reference["taskId"], reference["projectId"], reference["decisionId"]),
                         (original, self.project.id, decision))
        self.page.reload()
        expect(self.page.locator("#draft")).to_have_value("旧选项")
        expect(self.page.locator("#discardTarget")).to_be_visible()
        expect(self.page.get_by_role("button", name="新选项")).to_be_visible()
        self.page.locator("#sendForm").dispatch_event("submit")
        self.assertEqual(len(self.pending()), 1)
        self.page.locator("#discardTarget").tap()
        with self.page.expect_response(lambda r: r.url.endswith("/v1/tasks") and r.request.method == "POST") as sent:
            self.page.locator("#send").tap()
        self.assertEqual(sent.value.status, 202)
        self.assertEqual(sent.value.request.post_data_json["text"], "旧选项")
        self.assertNotIn("parentTaskId", sent.value.request.post_data_json)
        self.assertEqual(self.api.store.get_decision(other).id, other_decision)

    def test_choice_blocks_duplicate_draft_answer_while_queued_and_after_receipt(self):
        self.pair()
        task = self.open_question("查清运")
        draft = self.page.locator("#draft")
        draft.fill("也查一下上周")
        self.context.set_offline(True)
        self.page.get_by_role("button", name="查今天").tap()
        expect(self.page.get_by_role("button", name="查今天")).to_have_count(0)
        expect(draft).to_have_value("也查一下上周")
        expect(self.page.locator("#send")).to_be_disabled()
        self.page.locator("#sendForm").dispatch_event("submit")
        self.assertEqual([(item["target"], item["body"]["text"]) for item in self.pending()], [(task, "查今天")])
        self.context.set_offline(False)
        self.wait_for_receipts(1)
        expect(self.page.locator("#send")).to_be_disabled()
        expect(self.page.locator("#replyStatus")).to_have_text("这个问题已有答复。")
        expect(draft).to_have_value("也查一下上周")
        self.assertEqual(self.pending(), [])

    def test_host_rejected_stale_choice_cannot_be_sent_again_from_cached_question(self):
        device = self.pair()
        task = self.open_question("查清运", choices=("查今天",))
        lane = f"/v1/tasks/{task}/messages"
        choice = self.page.get_by_role("button", name="查今天")
        self.page.locator("#draft").fill("查下周")
        cached = self.page.evaluate("""async projectId =>
          (await fetch('/v1/conversation?projectId=' + encodeURIComponent(projectId))).json()
        """, self.project.id)
        self.page.route("**/v1/conversation?**", lambda route: route.fulfill(json=cached))
        self.page.evaluate("() => { window.tapOldChoice = document.querySelector('.choices button').onclick; }")
        self.context.set_offline(True)
        choice.tap()
        expect(self.page.locator("#thread .mine").last).to_have_text("查今天")
        decision = self.api.store.get_decision(task).id
        self.api.store.add_message(device_id=device, request_id=str(uuid4()), task_id=task,
                                   kind="answer", text="已从另一处回答", decision_id=decision,
                                   authorize=lambda *_: None)
        attempts = []
        self.page.on("request", lambda request: attempts.append(request.post_data_json)
                     if request.method == "POST" and request.url.endswith(lane) else None)
        with self.page.expect_response(lambda r: r.url.endswith(lane)) as rejected:
            self.context.set_offline(False)
        self.assertEqual(rejected.value.status, 409)
        self.assertEqual(rejected.value.json()["error"]["code"], "DECISION_STALE")
        expect(self.page.locator("#thread")).to_contain_text("未发送。问题已关闭。")
        self.refresh()
        expect(choice).to_have_count(0)
        expect(self.page.locator("#draft")).to_have_value("查下周")
        expect(self.page.locator("#send")).to_be_disabled()
        self.page.evaluate("window.tapOldChoice()")
        self.page.locator("#sendForm").dispatch_event("submit")
        self.assertEqual([item["body"]["decisionId"] for item in self.pending()], [decision])

        # The fact that the host closed this decision outlives the failed local record.
        self.page.once("dialog", lambda dialog: dialog.accept())
        self.page.get_by_role("button", name="移除", exact=True).tap()
        expect(self.page.locator("#thread")).not_to_contain_text("未发送。")
        self.page.reload()
        expect(self.page.locator("#thread")).to_contain_text("确认要查今天的吗？")
        expect(choice).to_have_count(0)
        expect(self.page.locator("#send")).to_be_disabled()
        self.assertEqual(self.pending(), [])
        self.assertEqual([attempt["decisionId"] for attempt in attempts], [decision])

    def test_offline_queue_controls_export_edit_withdraw_receipts_and_clear_on_exit(self):
        self.pair()
        self.context.set_offline(True)
        self.submit(self.page, "先留在本机")
        expect(self.page.get_by_text("保存在本机，待发送")).to_be_hidden()
        self.page.locator("#menu").tap()
        self.page.locator("#queueMenu summary").tap()
        record = self.page.locator("#outbox li").filter(has_text="先留在本机")
        expect(record).to_contain_text("保存在本机，待发送")
        self.page.once("dialog", lambda dialog: dialog.accept("更正后的待发消息"))
        record.get_by_role("button", name="编辑").tap()
        expect(self.page.locator("#outbox")).to_contain_text("更正后的待发消息")
        with self.page.expect_download() as exported:
            self.page.locator("#exportQueue").tap()
        operations = json.loads(Path(exported.value.path()).read_bytes())["operations"]
        self.assertEqual([item["body"]["text"] for item in operations], ["更正后的待发消息"])
        self.page.once("dialog", lambda dialog: dialog.accept())
        self.page.locator("#outbox").get_by_role("button", name="移除").tap()
        expect(self.page.locator("#queueMenu")).to_be_hidden()
        self.assertEqual(self.pending(), [])
        self.page.locator("#options").get_by_role("button", name="关闭").tap()
        self.submit(self.page, "这一条应送达")
        self.context.set_offline(False)
        self.wait_for_receipts(1)
        self.page.locator("#menu").tap()
        self.page.locator("#queueMenu summary").tap()
        expect(self.page.locator("#outbox")).to_contain_text("主机已收件")
        self.page.locator("#options").get_by_role("button", name="关闭").tap()
        self.context.set_offline(True)
        self.submit(self.page, "退出时清除")
        self.page.locator("#menu").tap()
        self.page.once("dialog", lambda dialog: dialog.accept())
        self.page.locator("#clearLogout").tap()
        expect(self.page.locator("#work")).to_be_hidden()
        expect(self.page.locator("#finishLogout")).to_be_visible()
        self.assertEqual(self.pending(), [])
        self.assertEqual(len(self.page.evaluate(OUTBOX)["received"]), 1)
        self.context.set_offline(False)
        self.page.locator("#finishLogout").tap()
        expect(self.page.locator("#pairForm")).to_be_visible()

    def test_stale_answer_and_invalid_operation_do_not_block_independent_delivery(self):
        device = self.pair()
        task = self.open_question("需要澄清的任务")
        expect(self.page.locator("#draft")).to_have_attribute("placeholder", "输入回答")
        self.context.set_offline(True)
        self.submit(self.page, "此回答已过时")
        self.assertEqual(self.pending()[0]["body"]["kind"], "answer")
        store = self.api.store
        store.add_message(device_id=device, request_id=str(uuid4()), task_id=task,
                          kind="answer", text="另一台设备已回答", decision_id=store.get_decision(task).id,
                          authorize=lambda *_: None)
        self.page.evaluate("""async project => {
          const db = await import(new URL('outbox.js', document.querySelector('link[rel=stylesheet]').href));
          const {scope} = await db.identity();
          const requestId = crypto.randomUUID();
          await db.enqueue({scope, requestId, action: 'create', label: 'invalid fixture',
            body: {requestId, projectId: project, text: ' '}}, null);
        }""", self.project.id)
        self.submit(self.page, "独立任务仍可送达")
        self.context.set_offline(False)
        expect(self.page.locator("#thread")).to_contain_text("问题已关闭")
        expect(self.page.locator("#thread")).to_contain_text("内容无效")
        self.wait_for_receipts(1)
        self.assertEqual(len(self.pending()), 2)

    def test_single_input_answers_an_open_question_with_free_text(self):
        self.pair()
        task = self.open_question("帮我看看日程")
        with self.page.expect_response(lambda response: response.url.endswith(f"/{task}/messages")) as answered:
            self.submit(self.page, "改查下周一。")
        self.assertEqual(answered.value.status, 202)
        self.assertEqual(answered.value.request.post_data_json["text"], "改查下周一。")
        expect(self.page.locator("#thread .mine")).to_have_text(["帮我看看日程", "改查下周一。"])
        self.page.locator("#menu").click()
        self.page.once("dialog", lambda dialog: dialog.accept())
        with self.page.expect_response(lambda response: response.url.endswith(f"/{task}/cancel")) as stopped:
            self.page.get_by_role("button", name="停止「帮我看看日程」").click()
        self.assertEqual(stopped.value.status, 202)
        expect(self.page.locator("#thread")).to_contain_text("已停止。")

    def test_health_only_shows_a_short_note_if_sending_is_blocked(self):
        self.pair()
        self.api.projections.record_readiness("unavailable", {
            self.project.id: AgentReadiness("claude_code", "needs_login", "AGENT_AUTH_REQUIRED", "standard"),
        })
        self.refresh()
        expect(self.page.locator("#blocked")).to_be_hidden()
        with self.page.expect_response(lambda r: r.request.method == "POST" and r.url.endswith("/v1/tasks")) as sent:
            self.submit(self.page, "主机收件，等待智能体")
        self.assertEqual(sent.value.status, 202)
        self.assertEqual(sent.value.json()["state"], "queued")
        self.page.locator("#menu").tap()
        self.page.locator("#networkScope summary").tap()
        expect(self.page.locator("#networkText")).to_have_text("标准模式下，智能体的网络访问不受限制。")
        self.page.locator("#options").get_by_role("button", name="关闭").tap()
        self.api.projections.set_intake(False)
        self.refresh()
        expect(self.page.locator("#blocked")).to_have_text("主机暂时无法收消息。")
        self.page.locator("#draft").fill("请查一下")
        expect(self.page.locator("#send")).to_be_disabled()
        self.api.projections.set_intake(True)
        self.refresh()
        expect(self.page.locator("#blocked")).to_be_hidden()
        expect(self.page.locator("#send")).to_be_enabled()

    def test_running_task_takes_guidance_and_completed_task_gets_a_linked_followup(self):
        self.api.store.register_project(
            replace(self.project.config, validation_command=(shutil.which("true"),)), project_id=self.project.id,
        )
        device = self.pair()
        task = self.add_task(device, "查一下垃圾车")
        coordinator, supervisor = self.coordinator()
        coordinator.tick()
        self.refresh()
        expect(self.page.locator("#thread")).to_contain_text("正在处理")
        with self.page.expect_response(lambda r: r.url.endswith(f"/{task}/messages")) as note:
            self.submit(self.page, "只查今天")
        self.assertEqual(note.value.status, 202)
        self.assertEqual(note.value.request.post_data_json["kind"], "guidance")
        expect(self.page.locator("#thread .mine")).to_have_text(["查一下垃圾车", "只查今天"])
        supervisor.launches[-1][1].output.joinpath("result.txt").write_text("首轮结果", encoding="utf-8")
        supervisor.exit(b'{"outcome":"complete","summary":"Initial report","outputs":["result.txt"]}')
        coordinator.tick()
        coordinator.tick()
        self.assertEqual(supervisor.launches[-1][3]["messages"][-1]["text"], "只查今天")
        supervisor.launches[-1][1].output.joinpath("result.txt").write_text("已查到", encoding="utf-8")
        supervisor.exit(json.dumps({"outcome": "complete", "summary": "今天来过了。",
                                    "outputs": ["result.txt"]}).encode())
        coordinator.tick()
        coordinator.tick()
        supervisor.exit()
        coordinator.tick()
        self.refresh()
        reply = self.page.get_by_role("button", name="今天来过了。")
        expect(reply).to_be_visible()
        expect(self.page.locator("#taskInfo")).to_be_hidden()
        reply.tap()
        expect(self.page.locator("#taskDetails")).to_contain_text("项目验证：通过")
        self.page.locator("#taskInfo").get_by_role("button", name="关闭").tap()
        with self.page.expect_response(lambda r: r.request.method == "POST" and r.url.endswith("/v1/tasks")) as followup:
            self.submit(self.page, "下次是哪天？")
        self.assertEqual(followup.value.status, 202)
        self.assertEqual(followup.value.request.post_data_json["parentTaskId"], task)

    def check_draft_after_offline_reload(self, text, route):
        draft = self.page.locator("#draft")
        draft.fill(text)
        self.wait_for_saved_draft(text)
        self.context.set_offline(True)
        self.page.reload()
        expect(draft).to_have_value(text)
        expect(self.page.locator("#send")).to_be_disabled()
        self.page.locator("#sendForm").dispatch_event("submit")
        self.assertEqual(self.pending(), [])
        self.context.set_offline(False)
        with self.page.expect_response(lambda r: r.request.method == "POST"
                                       and r.url.endswith(route)) as sent:
            self.page.locator("#send").tap()
        self.assertEqual(sent.value.status, 202)
        self.assertEqual(sent.value.request.post_data_json["text"], text)
        return sent.value.request.post_data_json

    def test_offline_reload_keeps_guidance_target_for_existing_draft(self):
        device = self.pair()
        task = self.add_task(device, "查垃圾车")
        coordinator, _ = self.coordinator()
        coordinator.tick()
        self.refresh()
        expect(self.page.locator("#thread")).to_contain_text("正在处理")
        body = self.check_draft_after_offline_reload("只查周一", f"/v1/tasks/{task}/messages")
        self.assertEqual(body["kind"], "guidance")

    def test_offline_reload_keeps_followup_target_for_existing_draft(self):
        device = self.pair()
        task = self.add_task(device, "查垃圾车")
        coordinator, supervisor = self.coordinator()
        coordinator.tick()
        supervisor.exit()
        coordinator.tick()
        self.assertEqual(self.api.store.get_task(task).state, "succeeded")
        self.refresh()
        expect(self.page.locator("#thread")).to_contain_text("Done")
        body = self.check_draft_after_offline_reload("下周还是这个时间吗？", "/v1/tasks")
        self.assertEqual(body["projectId"], self.project.id)
        self.assertEqual(body["parentTaskId"], task)

    def test_retryable_failure_can_be_retried_from_its_bubble(self):
        device = self.pair()
        task = self.add_task(device, "验证重试")
        coordinator, supervisor = self.coordinator()
        coordinator.tick()
        supervisor.exit(raw=b"")
        coordinator.tick()
        self.refresh()
        self.page.locator("#thread .bubble-info").tap()
        with self.page.expect_response(lambda r: r.url.endswith(f"/{task}/retry")) as retried:
            self.page.locator("#taskInfo").get_by_role("button", name="重试").tap()
        self.assertEqual(retried.value.status, 202)
        self.assertEqual(retried.value.json()["taskId"], task)

    def share_task_for_control(self, viewer, text):
        access = self.api.access
        invite = access.issue_invite({self.project.id: DEFAULT_PERMISSIONS})
        pairing_id, proof = str(uuid4()), secrets.token_urlsafe(32)
        access.pair(invite, pairing_id, proof, "Fixture owner device")
        access.approve(pairing_id)
        _, owner = access.complete(pairing_id, proof)
        task = self.add_task(owner.device_id, text)
        access.set_share(task, viewer, "control")
        return task

    def open_shared_question(self, viewer, text):
        task = self.share_task_for_control(viewer, text)
        coordinator, supervisor = self.coordinator()
        coordinator.tick()
        supervisor.exit(json.dumps({"outcome": "needs_input", "summary": "请确认",
                                    "question": "请问要继续吗？", "choices": ["继续"]}).encode())
        coordinator.tick()
        self.refresh()
        expect(self.page.locator("#thread")).to_contain_text("请问要继续吗？")
        return task

    def test_refresh_removes_withdrawn_share_even_after_loading_earlier_messages(self):
        viewer = self.pair(permissions=(*DEFAULT_PERMISSIONS, "read_shared", "control_shared"))
        shared_text = "撤回后不可见的主机正文 🧪"
        shared = self.open_shared_question(viewer, shared_text)
        draft = "应保留的回复"
        self.page.locator("#draft").fill(draft)
        for index in range(53):
            self.add_task(viewer, f"后来发出的消息 {index}")
        self.refresh()
        older = self.page.locator("#older")
        expect(older).to_be_visible()
        older.click()
        expect(self.page.locator("#thread")).to_contain_text(shared_text)

        self.api.access.set_share(shared, viewer, None)
        self.refresh()
        expect(self.page.locator("#thread")).not_to_contain_text(shared_text)
        expect(self.page.locator("#thread")).not_to_contain_text("请问要继续吗？")
        expect(self.page.locator("#replyUnavailable")).to_be_visible()
        expect(self.page.locator("#draft")).to_have_value(draft)
        expect(self.page.locator("#send")).to_be_disabled()

    def test_restoring_draft_rechecks_withdrawn_share_and_keeps_typed_reply(self):
        viewer = self.pair(permissions=(*DEFAULT_PERMISSIONS, "read_shared", "control_shared"))
        shared_text = "撤回后不可见的主机正文"
        shared = self.open_shared_question(viewer, shared_text)
        draft = "需要保留的本人草稿 🧪"
        self.page.locator("#draft").fill(draft)
        self.wait_for_saved_draft(draft)
        self.page.close()
        self.api.access.set_share(shared, viewer, None)

        fresh = self.context.new_page()
        fresh.goto(self.origin)
        expect(fresh.locator("#draft")).to_be_visible()
        saved = fresh.evaluate("""async text => {
          const db = await import(new URL('outbox.js', document.querySelector('link[rel=stylesheet]').href));
          const {scope} = await db.identity();
          return (await db.draftsFor(scope)).find(row => row.text === text).context;
        }""", draft)
        self.assertNotIn("label", saved)
        self.assertNotIn("canControl", saved)
        self.restore_draft(fresh, draft)
        expect(fresh.locator("#replyUnavailable")).to_be_visible()
        expect(fresh.locator("#thread")).not_to_contain_text(shared_text)
        expect(fresh.locator("#draft")).to_have_value(draft)
        expect(fresh.locator("#send")).to_be_disabled()
        self.assertEqual(self.pending(fresh), [])

        fresh.locator("#discardTarget").click()
        expect(fresh.locator("#draft")).to_have_value(draft)
        expect(fresh.locator("#send")).to_be_enabled()

    def test_remembers_the_selected_project_and_keeps_threads_separate(self):
        second = self.api.store.register_project(replace(self.project.config, name="另一个项目"))
        self.pair(projects=(self.project, second))
        project = self.page.locator("#project")
        expect(project).to_be_visible()
        project.select_option(self.project.id)
        self.submit(self.page, "第一个项目")
        self.wait_for_receipts(1)
        project.select_option(second.id)
        self.submit(self.page, "第二个项目")
        self.wait_for_receipts(2)
        self.page.reload()
        expect(project).to_have_value(second.id)
        expect(self.page.locator("#thread .mine")).to_have_text(["第二个项目"])
        project.select_option(self.project.id)
        expect(self.page.locator("#thread .mine")).to_have_text(["第一个项目"])

    def test_phone_question_report_and_existing_file_patch(self):
        store = self.api.store
        repo = Path(self.project.config.repository)
        (repo / "example.txt").write_text("original\n", encoding="utf-8")
        git(repo, "add", "example.txt")
        git(repo, "commit", "-m", "Add example file")
        codex = store.register_project(replace(self.project.config, name="文件检查", adapters=("codex",)))
        self.pair(projects=(self.project, codex))

        tools = Path(self.enterContext(TemporaryDirectory()))
        runtime = self.root / "runtime"
        profile = InferenceProfile(runtime, network_mode="standard")
        for project, fixture, adapter_type, supervisor_type in (
            (self.project, "fake_claude.py", ClaudeCodeAdapter, ClaudeScopeFixture),
            (codex, "fake_codex.py", CodexAdapter, CodexScopeFixture),
        ):
            agent, = project.config.adapters
            executable = tools / fixture
            source = Path(__file__).with_name("fixtures") / fixture
            executable.write_text(f"#!{sys.executable}\n" + source.read_text().split("\n", 1)[1])
            executable.chmod(0o700)
            supervisor = supervisor_type()
            self.addCleanup(supervisor.close)
            coordinator = Coordinator(
                store, runtime, {agent: adapter_type(executable, profile, readiness="ready")},
                supervisor=supervisor,
            )
            self.addCleanup(coordinator.close)
            self.page.locator("#project").select_option(project.id)
            for task_text, filename, summary, evidence in (
                ("列一下当前目录的文件。", "report.txt", "当前目录有 example.txt。", "当前目录有 example.txt。"),
                ("把文件 example.txt 的内容改成 agentset-smoke。", "changes.patch",
                 "Reviewed 文件." if agent == "claude_code" else "Updated example.", "-original\n+agentset-smoke\n"),
            ):
                with self.subTest(agent=agent, filename=filename):
                    with self.page.expect_response(
                        lambda response: response.url == self.origin + "/v1/tasks" and response.request.method == "POST",
                    ) as submitted:
                        self.submit(self.page, task_text)
                    self.assertEqual(submitted.value.status, 202)
                    task = submitted.value.json()["taskId"]
                    deadline = time.monotonic() + 5
                    while time.monotonic() < deadline:
                        coordinator.tick()
                        if store.get_task(task).state in ("succeeded", "failed"):
                            break
                        time.sleep(0.02)
                    self.assertEqual(store.get_task(task).state, "succeeded", store.get_events(task).items)

                    self.refresh()
                    result = self.page.locator("#thread .bubble").filter(has_text=summary)
                    expect(result).to_be_visible()
                    with self.page.expect_download() as saved:
                        result.get_by_role("link", name=f"下载 {filename}", exact=True).click()
                    self.assertEqual(saved.value.suggested_filename, filename)
                    self.assertIn(evidence, Path(saved.value.path()).read_text(encoding="utf-8"))
                    self.assertEqual((repo / "example.txt").read_text(encoding="utf-8"), "original\n")

    def test_conversation_pages_show_earlier_messages_and_verified_result_inline(self):
        device = self.pair()
        store = self.api.store
        task = self.add_task(device, "最早的消息 <img src=x> 🧪")
        for number in range(27):
            store.add_message(device_id=device, request_id=str(uuid4()), task_id=task,
                              text=f"附加内容 {number}", authorize=lambda *_: None)
        coordinator, supervisor = self.coordinator()
        coordinator.tick()
        report = supervisor.launches[-1][1].output / "result.txt"
        content = "已审阅 🧪".encode()
        report.write_bytes(content)
        supervisor.exit(b'{"outcome":"complete","summary":"<b>Verified</b>","outputs":["result.txt"]}')
        coordinator.tick()
        for number in range(26):
            self.add_task(device, f"后来的任务 {number}")

        self.refresh()
        thread = self.page.locator("#thread")
        expect(thread.locator(".bubble")).to_have_count(50)
        expect(thread.get_by_text("<b>Verified</b>", exact=False)).to_be_visible()
        with self.page.expect_download() as saved:
            thread.get_by_role("link", name="下载 result.txt").click()
        self.assertEqual(Path(saved.value.path()).read_bytes(), content)
        self.page.locator("#older").click()
        expect(thread.locator(".bubble")).to_have_count(55)
        expect(thread.locator(".bubble").first).to_have_text("最早的消息 <img src=x> 🧪")
        expect(thread.locator(".bubble").last).to_have_text("后来的任务 25")
        expect(thread.locator("img, b")).to_have_count(0)


if __name__ == "__main__":
    # Serve one isolated fixture for manual mobile emulation.
    with browser_fixture_directory() as directory, phone_fixture(Path(directory)) as (origin, api, project):
        print(origin, flush=True)
        print(api.access.issue_invite({project.id: DEFAULT_PERMISSIONS}), flush=True)
        input()
        for claim in api.access.pending():
            api.access.approve(claim["pairingId"])
        print("Approved fixture pairing.", flush=True)
        input()

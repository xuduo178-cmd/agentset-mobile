import asyncio
from contextlib import asynccontextmanager
from http.client import HTTPConnection
import json
from pathlib import Path
import re
import secrets
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from uuid import uuid4


class StartupSmokeTest(unittest.TestCase):
    def test_starts_in_an_empty_directory(self):
        asyncio.run(self.check_startup(), debug=False)

    async def check_startup(self):
        with TemporaryDirectory() as directory:
            async with self.server(directory) as connection:
                connection.request("GET", "/healthz")
                response = connection.getresponse()
                self.assertEqual(response.status, 200)
                self.assertEqual(json.load(response), {"status": "ok"})
            self.assertEqual(list(Path(directory).iterdir()), [])

    def test_configured_api_uses_the_local_operator_store(self):
        asyncio.run(self.check_configured_api(), debug=False)

    async def check_configured_api(self):
        with TemporaryDirectory() as directory:
            database = str(Path(directory) / "state.sqlite3")
            origin = "https://phone.example.test"

            def operate(*args):
                return subprocess.run(
                    [sys.executable, "-I", "-m", "agentset_mobile", "operator",
                     "--database", database, *args],
                    cwd=directory, capture_output=True, text=True, check=True, timeout=10,
                ).stdout.strip()

            claim = {
                "invite": operate("invite"), "deviceLabel": "Test phone",
                "pairingId": str(uuid4()), "proof": secrets.token_urlsafe(32),
            }
            headers = {"Host": "phone.example.test", "Origin": origin,
                       "Content-Type": "application/json"}
            async with self.server(directory, "--database", database, "--origin", origin) as connection:
                connection.request("GET", "/", headers={"Host": headers["Host"]})
                shell = connection.getresponse()
                self.assertEqual(shell.status, 200)
                self.assertEqual(shell.getheader("Cache-Control"), "no-store")
                self.assertEqual(shell.getheader("X-Frame-Options"), "DENY")
                self.assertIn("connect-src 'self'", shell.getheader("Content-Security-Policy"))
                self.assertIn(b'/app.js', shell.read())

                connection.request("GET", "/", headers={"Host": "wrong.example.test",
                                                       "X-Forwarded-Host": headers["Host"]})
                denied = connection.getresponse()
                self.assertEqual(denied.status, 403)
                self.assertEqual(json.load(denied)["error"]["code"], "ORIGIN_DENIED")

                connection.request("GET", "/v1/session", headers={
                    "Host": headers["Host"], "Tailscale-User-Login": "fixture@example.test",
                })
                forwarded = connection.getresponse()
                self.assertEqual(forwarded.status, 401)
                self.assertEqual(json.load(forwarded)["error"]["code"], "AUTH_REQUIRED")

                connection.request("POST", "/v1/pair", json.dumps(claim), headers=headers)
                response = connection.getresponse()
                self.assertEqual(response.status, 202)
                self.assertEqual(json.load(response)["pairingId"], claim["pairingId"])
                pending, = json.loads(operate("pending"))
                self.assertEqual(pending["deviceLabel"], claim["deviceLabel"])
                operate("approve", pending["pairingId"])

                connection.request("POST", "/v1/pair/complete", json.dumps({
                    "pairingId": claim["pairingId"], "proof": claim["proof"],
                }), headers=headers)
                response = connection.getresponse()
                self.assertEqual(response.status, 200)
                cookie = response.getheader("Set-Cookie").split(";", 1)[0]
                device_id = json.load(response)["deviceId"]

                connection.request("GET", "/v1/session", headers={"Host": headers["Host"], "Cookie": cookie})
                response = connection.getresponse()
                self.assertEqual(response.status, 200)
                self.assertEqual(json.load(response)["deviceId"], device_id)
                operate("revoke", device_id)
                connection.request("GET", "/v1/session", headers={"Host": headers["Host"], "Cookie": cookie})
                response = connection.getresponse()
                self.assertEqual(response.status, 401)
                self.assertEqual(json.load(response)["error"]["code"], "AUTH_REQUIRED")

    @asynccontextmanager
    async def server(self, directory, *args):
        service = await asyncio.create_subprocess_exec(
            sys.executable, "-I", "-m", "agentset_mobile", "--port", "0", *args,
            cwd=directory, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
        )
        try:
            port = await asyncio.wait_for(self.listening_port(service), timeout=10)
            connection = HTTPConnection("127.0.0.1", port, timeout=5)
            try:
                yield connection
            finally:
                connection.close()
        finally:
            if service.returncode is None:
                service.terminate()
            try:
                await asyncio.wait_for(service.communicate(), timeout=5)
            except TimeoutError:
                service.kill()
                await service.communicate()

    async def listening_port(self, service):
        # Port zero lets the OS choose a free port without a bind race.
        while line := await service.stdout.readline():
            if match := re.search(rb"Uvicorn running on http://127\.0\.0\.1:(\d+)", line):
                return int(match[1])
        self.fail("The service exited before listening on loopback")

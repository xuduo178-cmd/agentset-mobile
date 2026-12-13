"""Offline tests for native inference profiles's native and network enforcement."""

import errno
from pathlib import Path
import platform
import shutil
import socket
from socketserver import BaseRequestHandler, TCPServer
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Thread
import unittest
from unittest.mock import call, patch

from agentset_mobile import _inference, _native, _sandbox


_LOOPBACK = "127.0.0.1"
_NATIVE = Path("/usr/bin/true")


class InferenceAddressPolicyTest(unittest.TestCase):
    def test_checks_loopback_and_a_non_loopback_address_on_the_gateway_port(self):
        with patch.object(_inference.socket, "socket") as socket_factory:
            connect = socket_factory.return_value.__enter__.return_value.connect
            connect.side_effect = [PermissionError(errno.EACCES, ""), ConnectionRefusedError(errno.ECONNREFUSED, "")]
            _inference.check_address_policy("192.0.2.1", 3128, 8888)
        self.assertEqual(connect.call_args_list, [call((_LOOPBACK, 8888)), call(("192.0.2.1", 3128))])

    def test_timeout_unreachable_and_success_are_not_address_policy_denials(self):
        for outcome in (TimeoutError(), OSError(errno.ENETUNREACH, ""), None):
            with self.subTest(outcome=outcome), patch.object(_inference.socket, "socket") as factory:
                connect = factory.return_value.__enter__.return_value.connect
                connect.side_effect = [PermissionError(errno.EACCES, ""), outcome]
                with self.assertRaises(OSError):
                    _inference.check_address_policy("192.0.2.1", 3128, 8888)

    def test_unconfirmed_alternate_port_stops_before_proxy_requests(self):
        with (
            patch.object(_inference, "require_denied", side_effect=TimeoutError),
            patch.object(_inference, "_connect_status") as connect_status,
        ):
            with self.assertRaises(TimeoutError):
                _inference.check_gateway("192.0.2.1", 3128)
        connect_status.assert_not_called()


class SyntheticGatewayHandler(BaseRequestHandler):
    """Answer CONNECT locally without resolving or contacting any authority."""

    def handle(self):
        self.request.settimeout(1)
        request = bytearray()
        while b"\r\n\r\n" not in request and len(request) < 4096:
            chunk = self.request.recv(1024)
            if not chunk:
                return
            request.extend(chunk)
        start, host, *_ = bytes(request).split(b"\r\n")
        method, authority, version = start.split()
        if (method, host, version) != (b"CONNECT", b"Host: " + authority, b"HTTP/1.1"):
            return
        self.server.authorities.append(authority)
        response = self.server.overrides.get(authority)
        if response is None:
            allowed = {b"api.anthropic.com:443", b"platform.claude.com:443"}
            response = b"200 Established" if authority in allowed else b"403 Forbidden"
        self.request.sendall(b"HTTP/1.1 " + response + b"\r\n\r\n")


class ClaudeKernelProfileTest(unittest.TestCase):
    def setUp(self):
        try:
            version = _sandbox.abi()
        except (AttributeError, OSError):
            version = 0
        if version < 4:
            self.skipTest("requires Landlock ABI 4 and a supported Linux architecture")
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.checkout = self.root / "checkout"
        self.checkout.mkdir()

    def run_confined(self, script, *args):
        return subprocess.run(
            [sys.executable, "-c", script, str(self.checkout), str(_NATIVE), *map(str, args)],
            stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=8,
        )

    def test_dynamic_native_executable_can_run_and_workspace_executables_stay_denied(self):
        interpreter = _sandbox._NATIVE_LOADERS[platform.machine()]
        self.assertIn(interpreter.encode() + b"\0", _NATIVE.read_bytes())
        unapproved = self.checkout / "unapproved"
        shutil.copy2(_NATIVE, unapproved)
        host_file = self.root / "host.txt"
        host_file.write_text("outside sandbox", encoding="utf-8")
        result = self.run_confined("""
from pathlib import Path
import os
import subprocess
import sys
from agentset_mobile import _sandbox

checkout, native, unapproved, host_file = map(Path, sys.argv[1:])
_sandbox._confine([checkout], command=native, port=443)
_sandbox._restrict_descriptor_and_limit_calls(inference=True)
(checkout / "edit.txt").write_text("allowed")
for command in (unapproved, "/usr/bin/false"):
    try:
        subprocess.run([command], check=True)
    except PermissionError:
        pass
    else:
        raise AssertionError("An unapproved executable ran")
try:
    host_file.read_bytes()
except PermissionError:
    pass
else:
    raise AssertionError("A host file was readable")
os.execve(native, (str(native),), {})
""", unapproved, host_file)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_native_process_cannot_exec_the_loader_or_checkout_or_reopen_the_gate(self):
        unapproved = self.checkout / "workspace-elf"
        shutil.copy2(_NATIVE, unapproved)
        interpreter = _sandbox._native_loader()
        python = Path("/usr/bin/python3.12").resolve(strict=True)
        _, seccomp, _, _, _ = _native._NATIVE_ABI[platform.machine()]
        native_script = """
import ctypes
import errno
import os
import sys

loader, workspace, syscall = sys.argv[1:]
fd = os.open(loader, os.O_RDONLY)
for path, args in ((loader, [loader, workspace]), (fd, [loader, workspace]),
                   (workspace, [workspace])):
    try:
        os.execve(path, args, {})
    except OSError as error:
        assert error.errno == errno.ENOSYS, error
    else:
        raise AssertionError("An exec request returned")
os.close(fd)
libc = ctypes.CDLL(None, use_errno=True)
assert libc.syscall(int(syscall), 1, 8, None) == -1 and ctypes.get_errno() == errno.EPERM
assert libc.prctl(22, 2, None, 0, 0) == -1 and ctypes.get_errno() == errno.EPERM
print("native started; loader and checkout re-exec denied")
"""
        result = self.run_confined("""
from pathlib import Path
import sys
from agentset_mobile import _native, _sandbox

checkout = Path(sys.argv[1])
python, script, loader, workspace, syscall = sys.argv[3:]
_sandbox._confine([checkout], command=Path(python), port=443)
_sandbox._restrict_descriptor_and_limit_calls(inference=True)
with _native.start((python, "-I", "-S", "-c", script, loader, workspace, syscall)) as process:
    stdout = process.stdout.read()
    assert process.wait() == 0
    print(stdout.decode("utf-8"), end="")
""", python, native_script, interpreter, unapproved, seccomp)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "native started; loader and checkout re-exec denied\n")

    def start_gateway(self, **overrides):
        gateway = TCPServer((_LOOPBACK, 0), SyntheticGatewayHandler)
        gateway.overrides = {authority.encode(): response for authority, response in overrides.items()}
        gateway.authorities = []
        worker = Thread(target=gateway.serve_forever, kwargs={"poll_interval": 0.01})
        worker.start()
        self.addCleanup(gateway.server_close)
        self.addCleanup(worker.join, 3)
        self.addCleanup(gateway.shutdown)
        return gateway

    def run_gateway_check(self, gateway, forbidden_port, *, codex=False):
        return self.run_confined("""
from pathlib import Path
import sys
from agentset_mobile import _codex, _sandbox
from agentset_mobile._inference import check_gateway, require_denied

checkout, native = map(Path, sys.argv[1:3])
address, port, forbidden_port, vendor = sys.argv[3:]
_sandbox._confine([checkout], command=native, port=int(port))
_sandbox._restrict_descriptor_and_limit_calls(inference=True)
require_denied((address, int(forbidden_port)))
if vendor == "codex":
    check_gateway(address, int(port), _codex.AUTHORITIES, _codex.DENIED_AUTHORITIES)
else:
    check_gateway(address, int(port))
""", *gateway.server_address, forbidden_port, "codex" if codex else "claude")

    def test_live_gateway_port_is_allowed_and_other_live_port_is_denied(self):
        gateway = self.start_gateway()
        with socket.socket() as forbidden:
            forbidden.bind((_LOOPBACK, 0))
            forbidden.listen()
            # The control can reach the open port before entering Landlock.
            with socket.create_connection(forbidden.getsockname(), timeout=0.5):
                pass
            result = self.run_gateway_check(gateway, forbidden.getsockname()[1])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(gateway.authorities, [
            b"api.anthropic.com:443", b"platform.claude.com:443", b"example.com:443",
            b"claude.ai:443", b"api.anthropic.com:80", b"127.0.0.1:443",
        ])

    def test_open_or_unavailable_gateway_fails_closed(self):
        rejected = (
            ("example.com:443", b"200 Established", "did not explicitly deny"),
            ("api.anthropic.com:80", b"200 Established", "did not explicitly deny"),
            ("claude.ai:443", b"502 Bad Gateway", "did not explicitly deny"),
            ("platform.claude.com:443", b"403 Forbidden", "did not allow"),
            ("api.anthropic.com:443", b"200malformed", "response was invalid"),
        )
        for authority, response, message in rejected:
            with self.subTest(authority=authority, response=response):
                gateway = self.start_gateway(**{authority: response})
                with socket.socket() as forbidden:
                    forbidden.bind((_LOOPBACK, 0))
                    result = self.run_gateway_check(gateway, forbidden.getsockname()[1])
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(message, result.stderr)
                self.assertIn(authority.encode(), gateway.authorities)


    def test_codex_gateway_checks_both_approved_authorities_and_refuses_an_open_route(self):
        hosts = {
            "chatgpt.com:443": b"200 Established", "auth.openai.com:443": b"200 Established",
        }
        for opened in (False, True):
            with self.subTest(opened=opened):
                overrides = {**hosts, "api.openai.com:443": b"200 Established" if opened else b"403 Forbidden"}
                gateway = self.start_gateway(**overrides)
                with socket.socket() as forbidden:
                    forbidden.bind((_LOOPBACK, 0))
                    result = self.run_gateway_check(gateway, forbidden.getsockname()[1], codex=True)
                if opened:
                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn("did not explicitly deny", result.stderr)
                else:
                    self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(gateway.authorities[:2], [b"chatgpt.com:443", b"auth.openai.com:443"])
                self.assertIn(b"api.openai.com:443", gateway.authorities)

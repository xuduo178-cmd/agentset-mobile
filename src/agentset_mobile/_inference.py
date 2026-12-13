"""Checks for the operator's default-deny inference gateway."""

from dataclasses import dataclass
from ipaddress import IPv4Address
import re
import socket
from pathlib import Path
from time import monotonic, sleep


CLAUDE_AUTHORITIES = ("api.anthropic.com:443", "platform.claude.com:443")
CLAUDE_DENIED = ("example.com:443", "claude.ai:443", "api.anthropic.com:80", "127.0.0.1:443")
_STATUS_LINE = re.compile(rb"HTTP/1\.[01] ([1-5][0-9]{2})(?: [\t -~]*)?")
_HEADER_LIMIT = 8192
LOOPBACK = "127.0.0.1"
ADDRESS_CHECKED = "address-checked"
ADDRESS_CONFIRMED = "address-confirmed"


@dataclass(frozen=True)
class InferenceProfile:
    """Host-authorized native CLI identity and its pre-existing inference route."""

    home: Path
    address: str | None = None
    port: int | None = None
    address_control: str | None = None
    network_mode: str = "strict"
    claude_config_dir: Path | None = None

    def __post_init__(self):
        if not self.home.is_absolute() or self.network_mode not in ("strict", "standard"):
            raise ValueError("The adapter requires an absolute owner home and a valid network mode.")
        if self.claude_config_dir is not None and not self.claude_config_dir.is_absolute():
            raise ValueError("Provide an absolute path for --claude-config-dir.")
        if self.network_mode == "standard":
            if any(value is not None for value in (self.address, self.port, self.address_control)):
                raise ValueError("Gateway and address control options apply only in strict mode.")
            return
        ip = IPv4Address(self.address)
        if (ip.is_loopback or ip.is_unspecified or ip.is_reserved
                or ip.is_multicast or ip.is_link_local or type(self.port) is not int
                or not 1 <= self.port <= 65535):
            raise ValueError("The adapter requires an explicit isolated inference route and owner home.")
        if self.address_control is not None:
            control = IPv4Address(self.address_control)
            if control == ip or control.is_loopback or control.is_unspecified or control.is_multicast:
                raise ValueError("The inference control must be a separate non-loopback IPv4 address.")


def require_denied(endpoint: tuple[str, int]) -> None:
    """Only a permission error proves a connect was explicitly denied."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as stream:
        stream.settimeout(0.5)
        try:
            stream.connect(endpoint)
        except PermissionError:
            return
    raise OSError("An unapproved inference endpoint was reachable.")


def verify_live_control(address: str, port: int) -> None:
    """Check an operator-owned TCP listener from outside the worker scope."""
    with socket.create_connection((address, port), timeout=0.5):
        pass


def wait_for_marker(path: Path) -> bool:
    deadline = monotonic() + 2
    while monotonic() < deadline:
        if path.is_file():
            return True
        sleep(0.02)
    return False


def check_address_policy(control: str, port: int, loopback_port: int) -> None:
    # These controls are live outside the service. An explicit TCP refusal
    # is evidence only when the supervisor confirms their outside reachability.
    for endpoint in ((LOOPBACK, loopback_port), (control, port)):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as stream:
            stream.settimeout(0.5)
            try:
                stream.connect(endpoint)
            except (ConnectionRefusedError, PermissionError):
                continue
        raise OSError("An unapproved inference address was reachable.")


def _remaining(deadline: float) -> float:
    remaining = deadline - monotonic()
    if remaining <= 0:
        raise TimeoutError("The inference gateway check timed out.")
    return remaining


def _connect_status(endpoint: tuple[str, int], authority: str, deadline: float) -> int:
    request = f"CONNECT {authority} HTTP/1.1\r\nHost: {authority}\r\n\r\n".encode("ascii")
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as stream:
        stream.settimeout(_remaining(deadline))
        stream.connect(endpoint)
        stream.settimeout(_remaining(deadline))
        stream.sendall(request)
        response = bytearray()
        while b"\r\n\r\n" not in response:
            stream.settimeout(_remaining(deadline))
            chunk = stream.recv(min(1024, _HEADER_LIMIT - len(response)))
            if not chunk:
                raise OSError("The inference gateway did not send a complete response.")
            response.extend(chunk)
        match = _STATUS_LINE.fullmatch(response.split(b"\r\n", 1)[0])
        if match is None:
            raise OSError("The inference gateway response was invalid.")
        return int(match[1])


def check_gateway(
    address: str, port: int, allowed: tuple[str, ...] = CLAUDE_AUTHORITIES,
    denied: tuple[str, ...] = CLAUDE_DENIED,
) -> None:
    # Landlock must deny the same address at an unapproved port independently
    # of the scope's address filter. CONNECT probes carry no application data.
    require_denied((address, port - 1 if port == 65535 else port + 1))
    endpoint = (address, port)
    deadline = monotonic() + 3
    for authority in allowed:
        if not 200 <= _connect_status(endpoint, authority, deadline) < 300:
            raise OSError("The inference gateway did not allow a required destination.")
    for authority in denied:
        if _connect_status(endpoint, authority, deadline) != 403:
            raise OSError("The inference gateway did not explicitly deny an unapproved destination.")

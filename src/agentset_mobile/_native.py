"""Permit the trusted launcher's initial exec and close the kernel gate."""

from contextlib import contextmanager
import ctypes
import errno
import fcntl
import os
import platform
import select
import socket
import struct
from typing import BinaryIO

from ._sandbox import _Filter, _Instruction, _NOTIFY_RECV, _NOTIFY_SEND, _syscall


# audit architecture, seccomp, prctl, execve, execveat
_NATIVE_ABI = {
    "aarch64": (0xC00000B7, 277, 167, 221, 281),
    "x86_64": (0xC000003E, 317, 157, 59, 322),
}
_NOTIFY_SIZE = 80
_HANDSHAKE_SECONDS = 2


def _new_exec_listener() -> int:
    arch, seccomp, prctl, execve, execveat = _NATIVE_ABI[platform.machine()]
    load, equal, set_bits, ret = 0x20, 0x15, 0x45, 0x06
    deny = 0x00050000 | errno.EPERM
    rules = (
        (load, 0, 0, 4), (equal, 1, 0, arch), (ret, 0, 0, 0x80000000),
        (load, 0, 0, 0), (set_bits, 0, 1, 0x40000000), (ret, 0, 0, deny),
        # A later notification filter could otherwise replace this one.
        (equal, 0, 1, seccomp), (ret, 0, 0, deny),
        (equal, 0, 3, prctl), (load, 0, 0, 16), (equal, 0, 1, 22), (ret, 0, 0, deny),
        (load, 0, 0, 0),
        (equal, 1, 0, execve), (equal, 0, 1, execveat), (ret, 0, 0, 0x7FC00000),
        (ret, 0, 0, 0x7FFF0000),
    )
    instructions = (_Instruction * len(rules))(*(_Instruction(*rule) for rule in rules))
    program = _Filter(len(rules), instructions)
    # SECCOMP_SET_MODE_FILTER, SECCOMP_FILTER_FLAG_NEW_LISTENER
    return _syscall(seccomp, 1, 1 << 3, ctypes.byref(program))


def _exec_child(
    command: tuple[str, ...], channel: socket.socket, stdout: int, input_enabled: bool,
    input_fd: int | None, capture_stderr: bool, confine,
) -> None:
    try:
        os.dup2(stdout, 1)
        os.close(stdout)
        with open(os.devnull, "r+b", buffering=0) as null:
            os.dup2(1 if capture_stderr else null.fileno(), 2)
            if not input_enabled:
                os.dup2(null.fileno(), 0)
        if input_fd is not None:
            os.dup2(input_fd, 0)
        if confine is not None:
            confine()
        listener = _new_exec_listener()
        try:
            socket.send_fds(channel, [b"1"], [listener])
        finally:
            os.close(listener)
        channel.close()
        os.execve(command[0], command, os.environ)
    finally:
        os._exit(126)


def _continue_initial_exec(channel: socket.socket, pid: int) -> None:
    channel.settimeout(_HANDSHAKE_SECONDS)
    message, descriptors, flags, _ = socket.recv_fds(channel, 1, 1, socket.MSG_CMSG_CLOEXEC)
    try:
        if message != b"1" or len(descriptors) != 1 or flags & socket.MSG_CTRUNC:
            raise OSError("The native exec notification was not established.")
        listener = descriptors[0]
        poll = select.poll()
        poll.register(listener, select.POLLIN)
        if not any(event & select.POLLIN for _, event in poll.poll(_HANDSHAKE_SECONDS * 1000)):
            raise OSError("The initial native exec was not observed.")
        request = bytearray(_NOTIFY_SIZE)
        fcntl.ioctl(listener, _NOTIFY_RECV, request)
        cookie, sender, _, syscall, arch = struct.unpack_from("=QIIiI", request)
        expected_arch, _, _, execve, _ = _NATIVE_ABI[platform.machine()]
        if (sender, syscall, arch) != (pid, execve, expected_arch):
            raise OSError("The initial native exec request was invalid.")
        # Only the single-threaded trusted child can request this exec. It
        # has not run the CLI or read task input. Landlock still checks paths.
        response = struct.pack("=QqiI", cookie, 0, 0, 1)  # SECCOMP_USER_NOTIF_FLAG_CONTINUE
        fcntl.ioctl(listener, _NOTIFY_SEND, response)
    finally:
        # Without the listener every subsequent execve/execveat returns ENOSYS,
        # including attempts to execute the system loader as a program.
        for descriptor in descriptors:
            os.close(descriptor)


class _NativeProcess:
    def __init__(self, pid: int, stdout: BinaryIO):
        self.pid = pid
        self.stdout = stdout
        self.returncode = None

    def wait(self) -> int:
        if self.returncode is None:
            self.returncode = os.waitstatus_to_exitcode(os.waitpid(self.pid, 0)[1])
        return self.returncode


@contextmanager
def start(
    command: tuple[str, ...], *, input_enabled: bool = True, input_fd: int | None = None,
    capture_stderr: bool = False, confine=None,
):
    """Start one trusted binary inside the already restricted service."""
    parent, child = socket.socketpair(type=socket.SOCK_SEQPACKET)
    with parent, child:
        read_fd, write_fd = os.pipe()
        with os.fdopen(read_fd, "rb") as stdout:
            try:
                pid = os.fork()
            except OSError:
                os.close(write_fd)
                raise
            if pid == 0:
                parent.close()
                stdout.close()
                _exec_child(command, child, write_fd, input_enabled, input_fd, capture_stderr, confine)
            os.close(write_fd)
            child.close()
            process = _NativeProcess(pid, stdout)
            try:
                _continue_initial_exec(parent, pid)
                parent.close()
                yield process
            finally:
                parent.close()
                stdout.close()
                process.wait()

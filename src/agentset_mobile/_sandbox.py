"""Trusted exec shim for the Linux worker service, invoked with Python -I -S."""

import ctypes
import errno
import fcntl
import json
import os
from pathlib import Path
import platform
import socket
import stat
import sys


# Linux syscall numbers are shared by the supported Ubuntu architectures.
_CREATE_RULESET, _ADD_RULE, _RESTRICT_SELF = 444, 445, 446
_EXECUTE, _WRITE, _READ, _READ_DIR = (1 << bit for bit in range(4))
_TRUNCATE = 1 << 14
_READ_TREE = _EXECUTE | _READ | _READ_DIR
_WORKER_TREE = _READ_TREE | _WRITE | _TRUNCATE | sum(
    1 << bit for bit in (4, 5, 7, 8, 10, 12, 13)
)
_LIBC = ctypes.CDLL(None, use_errno=True)
_NATIVE_LOADERS = {
    "aarch64": "/lib/ld-linux-aarch64.so.1",
    "x86_64": "/lib64/ld-linux-x86-64.so.2",
}
_NOTIFY_RECV, _NOTIFY_SEND = 0xC0502100, 0xC0182101


class _PathRule(ctypes.Structure):
    _pack_ = 1
    _fields_ = [("access", ctypes.c_uint64), ("fd", ctypes.c_int)]


class _Instruction(ctypes.Structure):
    _fields_ = [
        ("code", ctypes.c_ushort), ("yes", ctypes.c_ubyte), ("no", ctypes.c_ubyte),
        ("value", ctypes.c_uint32),
    ]


class _Filter(ctypes.Structure):
    _fields_ = [("length", ctypes.c_ushort), ("instructions", ctypes.POINTER(_Instruction))]


def _restrict_descriptor_and_limit_calls(
    *, inference: bool = False, direct_network: bool = False, codex: bool = False,
) -> None:
    # seccomp_data stores the syscall number at byte 0 and each argument in an
    # eight-byte slot starting at 16. The supported native ABIs are little-endian.
    ioctl, descriptor, prlimit, create_socket = {
        "aarch64": (29, 25, 261, 198), "x86_64": (16, 72, 302, 41),
    }[platform.machine()]
    load_word, jump_equal, return_value = 0x20, 0x15, 0x06
    allow = _Instruction(return_value, 0, 0, 0x7FFF0000)
    deny = _Instruction(return_value, 0, 0, 0x00050000 | errno.EPERM)
    # CPython opens scripts using FIOCLEX and queries their terminal status.
    terminal_requests = (0x5451, 0x5450, 0x5401, 0x5413)  # FIOCLEX, FIONCLEX, TCGETS, TIOCGWINSZ
    if inference:
        # Timed sockets use FIONBIO to toggle blocking mode.
        terminal_requests += (0x5421, _NOTIFY_RECV, _NOTIFY_SEND)
    # Limit descriptor operations, including asynchronous I/O signal delivery.
    descriptor_commands = (
        fcntl.F_DUPFD, fcntl.F_DUPFD_CLOEXEC, fcntl.F_GETFD, fcntl.F_SETFD, fcntl.F_GETFL,
    )
    if codex:
        descriptor_commands += (fcntl.F_SETFL,)
    restrictions = {
        ioctl: [(24, terminal_requests)],
        descriptor: [(24, descriptor_commands)],
        prlimit: [(16, (0,))],
    }
    if inference:
        # Strict relies on TCP port rules. Standard also needs UDP for DNS.
        flags = (0, socket.SOCK_CLOEXEC, socket.SOCK_NONBLOCK, socket.SOCK_CLOEXEC | socket.SOCK_NONBLOCK)
        families = (socket.AF_INET, socket.AF_INET6) if direct_network else (socket.AF_INET,)
        kinds = (socket.SOCK_STREAM, socket.SOCK_DGRAM) if direct_network else (socket.SOCK_STREAM,)
        protocols = (0, socket.IPPROTO_TCP, socket.IPPROTO_UDP) if direct_network else (0, socket.IPPROTO_TCP)
        restrictions[create_socket] = [
            (16, families), (24, tuple(kind | flag for kind in kinds for flag in flags)), (32, protocols),
        ]
    program = [_Instruction(load_word, 0, 0, 0)]
    if codex:
        # The Codex HTTPS client sets O_NONBLOCK on its socket. Keep async
        # signal delivery and other writable status flags outside the policy.
        # F_GETFL can return the kernel's O_LARGEFILE bit on 64-bit Linux
        # even though libc defines O_LARGEFILE as zero for callers.
        largefile = {"aarch64": 0o400000, "x86_64": 0o100000}[platform.machine()]
        unsupported = ~(os.O_ACCMODE | os.O_NONBLOCK | largefile) & 0xFFFFFFFF
        program.extend((
            _Instruction(jump_equal, 0, 5, descriptor),
            _Instruction(load_word, 0, 0, 24),
            _Instruction(jump_equal, 0, 3, fcntl.F_SETFL),
            _Instruction(load_word, 0, 0, 32),
            _Instruction(0x45, 0, 1, unsupported),  # BPF_JSET
            deny,
            _Instruction(load_word, 0, 0, 0),
        ))
    for number, arguments in restrictions.items():
        checks = []
        for offset, allowed in arguments:
            checks.extend([
                _Instruction(load_word, 0, 0, offset),
                *(_Instruction(jump_equal, len(allowed) - i, 0, value)
                  for i, value in enumerate(allowed)), deny,
            ])
        checks.append(allow)
        program.extend([_Instruction(jump_equal, 0, len(checks), number), *checks])
    program.append(allow)
    instructions = (_Instruction * len(program))(*program)
    seccomp_filter = _Filter(len(program), instructions)
    if _LIBC.prctl(22, 2, ctypes.byref(seccomp_filter), 0, 0) != 0:  # PR_SET_SECCOMP, MODE_FILTER
        raise OSError("Unable to restrict descriptor and process limit operations.")


def _syscall(number: int, *args: object) -> int:
    result = _LIBC.syscall(number, *args)
    if result == -1:
        code = ctypes.get_errno()
        raise OSError(code, os.strerror(code))
    return result


def abi() -> int:
    if platform.machine() not in ("x86_64", "aarch64"):
        raise OSError("Unsupported architecture for the Landlock launcher.")
    return _syscall(_CREATE_RULESET, None, 0, 1)


def _native_loader() -> Path:
    loader = Path(_NATIVE_LOADERS[platform.machine()]).resolve(strict=True)
    info = loader.stat()
    if (not any(loader.is_relative_to(root) for root in ("/usr/lib", "/usr/lib64"))
            or not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o022):
        raise OSError("The system ELF interpreter is not trusted.")
    return loader


def _add_sign_in_rule(ruleset: int, path: Path) -> None:
    if not path.is_absolute() or not path.name or ".." in path.parts:
        raise OSError("The owner sign-in path must be absolute and canonical.")
    flags = os.O_PATH | os.O_CLOEXEC | os.O_NOFOLLOW
    directory = os.open(path.anchor, flags | os.O_DIRECTORY)
    try:
        for part in path.parts[1:-1]:
            child = os.open(part, flags | os.O_DIRECTORY, dir_fd=directory)
            os.close(directory)
            directory = child
        fd = os.open(path.name, flags, dir_fd=directory)
    except FileNotFoundError:
        return
    finally:
        os.close(directory)
    try:
        # Authorize the same inode we validate. The shim never reads its bytes.
        info = os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
                or info.st_nlink != 1 or info.st_mode & 0o022):
            raise OSError("The owner sign-in path is not an owned regular file.")
        rule = _PathRule(_READ, fd)
        _syscall(_ADD_RULE, ruleset, 1, ctypes.byref(rule), 0)
    finally:
        os.close(fd)


def _confine(
    writable: list[Path], *, command: Path | None = None, sign_in: tuple[Path, ...] = (),
    read_only: tuple[Path, ...] = (), writable_files: tuple[Path, ...] = (), port: int | None = None,
) -> None:
    version = abi()
    if version < (4 if port else 3):
        raise OSError("The required Landlock ABI is unavailable.")
    handled = (1 << (16 if version >= 5 else 15)) - 1
    # Landlock network bits cover TCP bind and connect separately.
    attributes = (ctypes.c_uint64 * (2 if port else 1))(handled, *([3] if port else []))
    ruleset = _syscall(_CREATE_RULESET, ctypes.byref(attributes), ctypes.sizeof(attributes), 0)
    try:
        worker_access = _WORKER_TREE & ~_EXECUTE if command else _WORKER_TREE
        system_access = _READ_TREE & ~_EXECUTE if command else _READ_TREE
        rules = [(path, worker_access) for path in writable]
        rules.extend((path, _READ | _READ_DIR) for path in read_only)
        rules.extend((path, _READ | _WRITE | _TRUNCATE) for path in writable_files)
        rules.extend(
            (Path(path), system_access) for path in ("/usr/bin", "/usr/lib", "/usr/lib64")
            if Path(path).is_dir()
        )
        rules.extend([
            (Path("/etc/ld.so.cache"), _READ),
            (Path("/dev/null"), _READ | _WRITE),
            (Path("/dev/urandom"), _READ),
        ])
        if command:
            rules.append((command, _READ | _EXECUTE))
            # The kernel checks execute permission on PT_INTERP separately
            # from the binary. Grant only the stock loader, not its directory.
            rules.append((_native_loader(), _EXECUTE))
            rules.append((Path("/etc/ssl/certs"), _READ | _READ_DIR))
            if port is None:
                rules.extend((Path(path), _READ) for path in (
                    "/etc/resolv.conf", "/etc/hosts", "/etc/nsswitch.conf", "/etc/gai.conf",
                ) if Path(path).is_file())
        for path, access in rules:
            fd = os.open(path, os.O_PATH | os.O_CLOEXEC)
            try:
                rule = _PathRule(access, fd)
                _syscall(_ADD_RULE, ruleset, 1, ctypes.byref(rule), 0)
            finally:
                os.close(fd)
        if command:
            for path in sign_in:
                _add_sign_in_rule(ruleset, path)
        if port:
            net_port = (ctypes.c_uint64 * 2)(2, port)
            _syscall(_ADD_RULE, ruleset, 2, ctypes.byref(net_port), 0)
        if _LIBC.prctl(38, 1, 0, 0, 0) != 0:  # PR_SET_NO_NEW_PRIVS
            raise OSError("Unable to enforce no-new-privileges.")
        _syscall(_RESTRICT_SELF, ruleset, 0)
    finally:
        os.close(ruleset)


def _preserve_codex_modes() -> None:
    # Codex 0.166 requests mode 0700 for its temp directory and 0644 for
    # its installation ID. The runner creates them under umask 0077.
    # Report success for those requests without executing either chmod.
    arch, fchmod, fchmodat = {
        "aarch64": (0xC00000B7, 52, 53), "x86_64": (0xC000003E, 91, 268),
    }[platform.machine()]
    load_word, equal, ret = 0x20, 0x15, 0x06
    skip_success, deny, allow = 0x00050000, 0x00050000 | errno.EPERM, 0x7FFF0000
    program = [
        _Instruction(load_word, 0, 0, 4), _Instruction(equal, 1, 0, arch),
        _Instruction(ret, 0, 0, deny), _Instruction(load_word, 0, 0, 0),
    ]
    for number, offset, mode in ((fchmod, 24, 0o644), (fchmodat, 32, 0o700)):
        program.extend((
            _Instruction(equal, 0, 4, number),
            _Instruction(load_word, 0, 0, offset),
            _Instruction(equal, 0, 1, mode),
            _Instruction(ret, 0, 0, skip_success),
            _Instruction(ret, 0, 0, deny),
        ))
    program.append(_Instruction(ret, 0, 0, allow))
    instructions = (_Instruction * len(program))(*program)
    seccomp_filter = _Filter(len(program), instructions)
    if _LIBC.prctl(22, 2, ctypes.byref(seccomp_filter), 0, 0) != 0:
        raise OSError("Unable to preserve private Codex startup modes.")


def _check_service_limits(*, inference: bool = False) -> None:
    with open("/proc/self/cgroup", encoding="ascii") as file:
        entry = file.readline().strip()
    if not entry.startswith("0::/"):
        raise OSError("A unified cgroup is required.")
    group = Path("/sys/fs/cgroup") / entry.removeprefix("0::/")
    for name in ("cpu.max", "pids.max", "memory.max"):
        if (group / name).read_text(encoding="ascii").split()[0] == "max":
            raise OSError("A worker cgroup resource limit is missing.")
    if inference:
        return
    try:
        with socket.socket():
            pass
    except OSError as error:
        if error.errno != errno.EPERM:
            raise
    else:
        raise OSError("The worker syscall policy is inactive.")


def _run_native(
    vendor: str, command: tuple[str, ...], profile: dict, directories: list[Path], scope: Path,
) -> None:
    # Python -I -S excludes the checkout and user packages from imports.
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from agentset_mobile import _claude, _codex
    from agentset_mobile._native import start
    from agentset_mobile._inference import (
        ADDRESS_CHECKED, ADDRESS_CONFIRMED, check_address_policy, check_gateway, wait_for_marker,
    )

    checkout, scratch, output = directories
    home = Path(profile["home"])
    address, port = profile["address"], profile["port"]
    mode = profile["network_mode"]
    if mode not in ("strict", "standard"):
        raise OSError("The network mode is invalid.")
    strict = mode == "strict"
    _check_service_limits(inference=True)
    if strict:
        check_address_policy(profile["address_control"], port, profile["loopback_port"])
        (scope / ADDRESS_CHECKED).touch(exist_ok=False)
        if not wait_for_marker(scope / ADDRESS_CONFIRMED) or not (scope / "permit").is_file():
            raise OSError("The host did not confirm the address isolation control.")
    port = port if strict else None
    config_dir = profile.get("claude_config_dir") if vendor == "--claude" else None
    if vendor == "--codex":
        # The trusted shim grants only this inode before imposing the child's
        # narrower view. The shim never reads the contents of this file.
        sign_in = (home / "auth.json",)
    elif config_dir is not None:
        config_path = Path(config_dir)
        if any(config_path.is_relative_to(directory) for directory in directories):
            raise OSError("The Claude configuration directory must be outside the task workspace.")
        sign_in = (config_path / ".credentials.json",)
    else:
        sign_in = (home / ".claude" / ".credentials.json", home / ".claude.json")
    review = profile.get("review", False)
    _confine(
        [scratch] if review else directories, command=Path(command[0]), sign_in=sign_in,
        read_only=(checkout, output) if review else (), port=port,
    )
    _restrict_descriptor_and_limit_calls(
        inference=True, direct_network=not strict, codex=vendor == "--codex",
    )
    if strict:
        if vendor == "--codex":
            check_gateway(address, port, _codex.AUTHORITIES, _codex.DENIED_AUTHORITIES)
        else:
            check_gateway(address, port)
    os.chdir(checkout)
    os.umask(0o077)
    os.environ.clear()
    os.environ.update({
        "PATH": "/usr/bin:/bin", "LANG": "C.UTF-8", "HOME": str(home), "TMPDIR": str(scratch),
        "XDG_CACHE_HOME": str(scratch), "AGENTSET_OUTPUT": str(output),
        "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1", "ENABLE_CLAUDEAI_MCP_SERVERS": "false",
        "CLAUDE_CODE_STARTUP_FAILURE_RESULTS": "1",
        "PYTHONDONTWRITEBYTECODE": "1",
    })
    if config_dir is not None:
        os.environ["CLAUDE_CONFIG_DIR"] = config_dir
    if strict:
        route = f"http://{address}:{port}"
        os.environ.update({"HTTPS_PROXY": route, "HTTP_PROXY": route})
    if vendor == "--codex":
        _run_codex(command[0], sign_in, port, directories, profile["probe"], review)
    else:
        if profile["probe"]:
            print(_claude.probe(command[0], launch=start))
        else:
            print(json.dumps(_claude.run_round(command, launch=start)))


def _run_codex(
    executable: str, sign_in: tuple[Path, ...], port: int | None,
    directories: list[Path], is_probe: bool, review: bool,
) -> None:
    from functools import partial
    from tempfile import TemporaryDirectory, TemporaryFile

    from agentset_mobile._codex import SCHEMA, invocation, probe, prompt, run_round
    from agentset_mobile._native import start
    from agentset_mobile._results import ResultError, failure

    checkout, scratch, _ = directories
    with TemporaryDirectory(prefix="codex-", dir=scratch) as path:
        root = Path(path)
        run, codex_home = root / "state", root / "home"
        run.mkdir(mode=0o700)
        codex_home.mkdir(mode=0o700)
        cli_tmp = codex_home / "tmp"
        cli_tmp.mkdir(mode=0o700)
        installation_id = codex_home / "installation_id"
        installation_id.touch(mode=0o600)
        # Login status loads configuration before it checks sign-in. Give both
        # commands an empty configuration context and a read-only reference to
        # the existing sign-in inode.
        (codex_home / "auth.json").symlink_to(sign_in[0])
        os.chdir(run)
        os.environ.pop("AGENTSET_OUTPUT")
        os.environ.update({
            "HOME": str(run), "CODEX_HOME": str(codex_home), "TMPDIR": str(run),
            "XDG_CACHE_HOME": str(run), "RUST_LOG": "off",
        })
        def isolate() -> None:
            _confine(
                [run, cli_tmp], command=Path(executable), sign_in=sign_in,
                read_only=(codex_home,), writable_files=(installation_id,), port=port,
            )
            _preserve_codex_modes()

        launch = partial(start, confine=isolate)
        if is_probe:
            print(probe(executable, launch=launch))
            return
        try:
            raw = sys.stdin.buffer.read(128 * 1024 + 1)
            if len(raw) > 128 * 1024:
                raise ResultError("RESULT_INVALID")
            data, files = prompt(raw, checkout, review=review)
            (run / "schema.json").write_text(json.dumps(SCHEMA), encoding="utf-8")
            with TemporaryFile(dir=run) as stream:
                stream.write(data)
                stream.seek(0)
                result = run_round(
                    invocation(executable, run, review=review), checkout, files,
                    review=review, launch=partial(launch, input_fd=stream.fileno()),
                )
        except ResultError as error:
            result = failure(error.code)
        print(json.dumps(result))


def main() -> None:
    gate, checkout, scratch, output, *command = sys.argv[1:]
    try:
        # The coordinator removes this service-owned gate before determining
        # emptiness. A delayed launch then exits without invoking the worker.
        with open(gate, "rb") as permit:
            if permit.read(2) != b"1":
                raise OSError("Launch permit is invalid.")
        directories = [Path(checkout), Path(scratch), Path(output)]
        if command[0] in ("--claude", "--codex"):
            _run_native(command[0], tuple(command[2:]), json.loads(command[1]), directories, Path(gate).parent)
            return
        _check_service_limits()
        _confine(directories)
        _restrict_descriptor_and_limit_calls()
        os.chdir(checkout)
        os.umask(0o077)
        os.execve(command[0], command, {
            "PATH": "/usr/bin:/bin", "LANG": "C.UTF-8", "HOME": scratch, "TMPDIR": scratch,
            "AGENTSET_OUTPUT": output, "PYTHONDONTWRITEBYTECODE": "1",
        })
    except OSError as error:
        # The coordinator records a stable failure; raw diagnostics are private.
        print(f"Worker setup failed ({error.errno or 'unavailable'}).", file=sys.stderr)
        sys.exit(125)


if __name__ == "__main__":
    main()

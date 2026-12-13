"""Commands that are available only to the local host operator."""

import json
import os
from pathlib import Path
import stat

from ._access import DEFAULT_PERMISSIONS, PERMISSIONS, DeviceAccess
from .store import ProjectConfig, Store, StoreError
from .workspace import WorkspaceError, private_root


def open_local_store(database: Path) -> Store:
    root = private_root(database.parent)
    path = root / database.name
    if path.exists() or path.is_symlink():
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_nlink != 1:
            raise WorkspaceError("The database must be an owned, regular file in the private directory.")
    return Store(path)


def add_operator_parser(subparsers) -> None:
    operator = subparsers.add_parser("operator", help="Manage devices and projects locally")
    operator.add_argument("--database", type=Path, required=True)
    commands = operator.add_subparsers(dest="operation", required=True)

    project = commands.add_parser("add-project", help="Register an approved Git repository")
    project.add_argument("--name", required=True)
    project.add_argument("--repository", type=Path, required=True)
    project.add_argument("--baseline-ref", required=True)
    project.add_argument("--agent", choices=("claude_code", "codex"), action="append")
    project.add_argument("--timeout-seconds", type=int, default=300)
    project.add_argument("--storage-bytes", type=int, default=64 * 1024 * 1024)
    project.add_argument("--compute-seconds", type=int, default=300)

    invite = commands.add_parser("invite", help="Issue an invite")
    invite.add_argument("--reclaim", metavar="DEVICE_ID")
    invite.add_argument("--lifetime", type=int, metavar="SECONDS")
    commands.add_parser("pending", help="Show pending pairing claims")
    approve = commands.add_parser("approve", help="Approve a matching local pairing claim")
    approve.add_argument("pairing_id")
    reject = commands.add_parser("reject", help="Reject a matching local pairing claim")
    reject.add_argument("pairing_id")
    revoke = commands.add_parser("revoke", help="Revoke a device and its sessions")
    revoke.add_argument("device_id")

    grants = commands.add_parser("grants", help="Replace the effective grants within the device ceiling")
    grants.add_argument("device_id")
    for command in (invite, approve, grants):
        command.add_argument(
            "--grant", metavar="PROJECT_ID[=PERMISSIONS]", action="append",
            help="Comma-separated permissions, or omit the names to grant create, read_own and control_own",
        )

    share = commands.add_parser("share", help="Set one cross-device task share")
    share.add_argument("task_id")
    share.add_argument("device_id")
    share.add_argument("access", choices=("read", "control", "remove"))
    remove = commands.add_parser("remove-artifact", help="Remove bytes from a published attachment")
    remove.add_argument("task_id")
    remove.add_argument("artifact_id")


def _grants(values: list[str] | None) -> dict:
    grants = {}
    for value in values or ():
        project, separator, names = value.partition("=")
        permissions = tuple(names.split(",")) if names else ()
        if not separator:
            permissions = DEFAULT_PERMISSIONS
        if not project or project in grants or set(permissions) - set(PERMISSIONS):
            raise StoreError("INVALID_REQUEST")
        grants[project] = permissions
    return grants


def run_operator(store: Store, args) -> None:
    if args.operation == "add-project":
        registered = store.register_project(ProjectConfig(
            args.name, str(args.repository), args.baseline_ref, tuple(args.agent or ["claude_code"]),
            args.timeout_seconds, args.storage_bytes, args.compute_seconds,
        ))
        print(json.dumps({"projectId": registered.id, "name": registered.config.name}))
        return

    access = DeviceAccess(store)
    match args.operation:
        case "remove-artifact":
            store.remove_artifact(args.task_id, args.artifact_id)
        case "invite":
            print(access.issue_invite(
                _grants(args.grant), reclaim_device_id=args.reclaim, lifetime_seconds=args.lifetime,
            ))
        case "pending":
            print(json.dumps(access.pending()))
        case "approve":
            access.approve(args.pairing_id, None if args.grant is None else _grants(args.grant))
        case "reject":
            access.reject(args.pairing_id)
        case "revoke":
            access.revoke(args.device_id)
        case "grants":
            access.set_grants(args.device_id, _grants(args.grant))
        case "share":
            access.set_share(args.task_id, args.device_id, None if args.access == "remove" else args.access)

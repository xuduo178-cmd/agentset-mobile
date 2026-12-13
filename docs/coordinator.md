# Coordinator and containment

The host-side `Coordinator.run()` loop polls SQLite and can run while all clients are disconnected. It accepts host-configured synthetic adapter commands and the scoped Claude Code adapter. The private API commits task operations to the same database.

Set the host's execution limit with the `max_running` argument to `Coordinator`, which defaults to one. Coordinators sharing a store use the same limit. Each task owns at most one round at a time. A round holds a slot from launch intent through confirmed scope exit, including after a restart or unconfirmed interruption. Result processing and retained workspaces do not hold slots.

A round freezes its input sequence before invoking the supervisor. Clarification, queued guidance and an optional project check can advance the same attempt to another round. Decisions and operation receipts are stored in SQLite. The coordinator caps each attempt at eight rounds and fails visibly if the bounded input context cannot contain the accepted guidance. A check uses the same containment as the adapter and has no adapter input stream.

At admission, a follow-up freezes the visible parent's request and any safe result summary in SQLite. Each worker round receives that request in `parent` and its summary in `parentSummary`. The child uses the baseline selected for its own admission.

Admission pins the selected commit in the approved repository under `refs/agentset/baselines/` before it commits the receipt. During an upgrade, unavailable legacy baselines are recorded as pending, and tasks with pinned baselines can continue. The coordinator retries a pending pin before that task can be claimed, verifying the registered repository identity and exact recorded commit. Keep the pin namespace for the lifetime of the corresponding tasks. An attempt uses a separate checkout with Git metadata outside its writable directories. Preparation uses the fixed commit and a fresh index with controlled Git settings. The coordinator verifies the repository identity, commit and workspace intent on recovery. Ambiguous preparation is renamed for local inspection. Keep the runtime directory and the SQLite database on service-owned local storage and use the same runtime directory for every process coordinating that database.

Each coordinator renews its live leases while polling, even when a peer holds the shared lock for host operations. After a restart, a new coordinator can take over when the old lease expires. It can reuse verified prelaunch preparation or finalize a staged result after confirming scope emptiness. A launch without staged evidence is interrupted even if the command may have completed. Cancellation takes precedence when its state transition commits first. Retry requires proof that the previous scope is empty and creates a new workspace at the same pinned commit. Earlier work remains in the runtime directory for local inspection.

Disabling a project during preparation returns the task to the queue. Launch and finalization both apply the current project policy. A checkpoint that needs a withdrawn adapter or required check fails with a policy diagnostic. A staged result can still finish under a shorter adapter sequence when it has sufficient evidence.

## Artifact publication

A synthetic adapter can declare `outputs` on a `complete` result. Each entry is a relative filename under `AGENTSET_OUTPUT`. The publisher accepts ordinary UTF-8 text files with `.txt`, `.md`, `.csv`, `.json`, `.html` or `.htm` extensions. It uses basenames as attachment names and requires them to be unique. The host can add a text patch against the pinned commit, an inline report and evidence from a successful configured check. The limits are 16 files, 4 MiB per file and 8 MiB total, further bounded by the project's current and admitted storage limits.

After scope exit, the host reviews the evidence and copies the bytes, lengths and digests into SQLite. One final transaction makes the complete manifest visible alongside the success state and publication event. Recovery can reuse a fully staged snapshot. A cancellation or a checkpoint for additional work discards unpublished copies. Flagged evidence stays in private runtime files for local review. A subsequent publication requires an eligible, reviewed result.

The host freezes the remaining execution budget when it confirms scope exit. The next round uses that budget even after a publication delay or retry. The host loop collects results outside the shared scheduling lock so queued work can use a freed slot during collection. A recoverable SQLite storage error leaves the work pending for the same loop to retry.

The coordinator records cleanup jobs for the published attempt in the success transaction. A separate maintenance worker retries filesystem failures with backoff while the coordinator schedules queued work. Failed and interrupted attempts remain on the host for inspection, including when a later attempt succeeds.

## Ubuntu 24.04 boundary

The implementation uses a systemd user manager, cgroup v2 with CPU, memory and PID controllers, and Linux Landlock ABI 3 or newer on x86-64 or arm64. It uses Python 3.12 from the Ubuntu system installation for the trusted launch shim. The manager needs permission to delegate the controllers to its services. The worker runs with the account's UID and a narrower kernel-enforced privilege set. The setup requires no root commands or unprivileged user namespaces.

Each launch has a unique transient service. The host revokes the launch permit before asking systemd to stop the service, so a late start cannot execute the worker. systemd signals the full cgroup, allows one second for graceful exit, and escalates. The coordinator checks the manager's unit state and cgroup population before it records the scope as empty. A missing or unreachable manager leaves stop unconfirmed.

Landlock grants file writes inside the task checkout, scratch and output directories. The worker can read the system executables and libraries it needs, the dynamic loader cache and specific device files. A syscall allowlist denies network sockets, namespaces, cross-process signals, and metadata mutations such as chmod and timestamp changes. The worker can use `fcntl` to duplicate descriptors and manage close-on-exec, with asynchronous I/O signal configuration denied. The worker receives a minimal environment and bounded standard streams. The original checkout, host Git metadata, other workspaces, service database and owner credentials stay outside the worker's file access.

Per-service resource limits include 256 MiB of memory, 32 processes and threads, an aggregate CPU quota of one core, a runtime limit, and a per-file limit of up to 1 MiB. The coordinator checks aggregate workspace size at round boundaries. These checks do not impose a hard aggregate disk or inode quota during execution. The boundary allows filesystem metadata queries and runs on a shared kernel and Unix account. It relies on the operator controlling the service user, runtime directory, Git repositories and approved commands. The default scope denies networking. The [Claude Code profile](claude-code.md) defaults to a fail-closed, operator-approved inference route. The operator can explicitly choose Standard to allow unrestricted network destinations for the native CLI scope.

See [systemd.service](https://www.freedesktop.org/software/systemd/man/255/systemd.service.html), [systemd.exec](https://www.freedesktop.org/software/systemd/man/255/systemd.exec.html), and [Linux Landlock](https://docs.kernel.org/6.8/userspace-api/landlock.html).

## Tests

Run `python -m unittest discover -s tests -v` in an environment with the package installed. The store, polling, recovery and transition tests use temporary local repositories and an independent supervisor double. The `UbuntuContainmentTest` cases use real systemd services when the runtime provides the required Linux and user-manager capabilities. They skip when those prerequisites are unavailable.

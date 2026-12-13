# Claude Code on the host

The adapter targets the native Linux Claude Code CLI **2.1.332**. It uses print
mode with JSON Lines and a JSON Schema. Each round gets a fresh CLI run with the
durable request and accepted messages on stdin. A clarification closes the
scope and waits for its matching answer. The next round sees the same checkout
and the accepted answer. The coordinator publishes a patch or reviewable report
only after scope exit and its own evidence checks.

## Start the queue worker

Run from the owner's existing Claude Code execution account. Register a project
with `operator add-project --agent claude_code` and run a separate host-side
worker against the private API's SQLite database. Strict is the default. It
requires the approved route and a verified host address policy.

```sh
python -m agentset_mobile claude-worker \
  --database "$AGENTSET_DATABASE" --runtime "$AGENTSET_RUNTIME" \
  --executable "$(command -v claude)" --egress "$CLAUDE_INFERENCE_ROUTE" \
  --address-control "$CLAUDE_ADDRESS_CONTROL"
```

Use the absolute path to the native binary. Set `CLAUDE_INFERENCE_ROUTE` to the
IPv4 address and TCP port of an existing host-approved HTTP CONNECT endpoint
that permits TLS tunnels to `api.anthropic.com` and `platform.claude.com`
only. The CLI handles TLS and its own existing Linux sign-in.

Choose Standard explicitly on the host to allow the CLI to connect to
unrestricted network destinations. Standard keeps the same filesystem, native
launch and Claude tool permission boundaries. Health and task views display
`Network unrestricted in Standard mode.` Project checks still run in their
offline scopes. A failed Strict launch leaves the adapter unavailable.

```sh
python -m agentset_mobile claude-worker --network-mode standard \
  --database "$AGENTSET_DATABASE" --runtime "$AGENTSET_RUNTIME" \
  --executable "$(command -v claude)"
```

Both modes require seccomp user notification and systemd cgroup limits.
Strict requires Landlock ABI 4 and an effective default-deny address
policy with explicit rejection. Set `CLAUDE_ADDRESS_CONTROL` to a different
owner-controlled, non-loopback IPv4 address with a live TCP listener on the
gateway port. The supervisor verifies that listener from outside the scope
before and after the in-scope check, and holds its own loopback listener while
the check runs. The worker scope must receive an explicit TCP refusal or kernel
permission denial for both controls. A timeout establishes no denial, so a
systemd packet filter that only drops packets leaves the adapter unavailable.
The launcher also verifies Landlock denies an alternate gateway port and
requires successful CONNECT responses for the two approved destinations and
403 responses for unauthorized controls.

The scoped probe checks the binary version and `claude auth status` after the
containment checks. The private API reads the cached status. An unmet
prerequisite keeps the adapter unavailable and leaves work queued.

In Strict, the kernel permits TCP connections only to the configured address
and port. Standard uses filesystem-only Landlock (ABI 3 or newer).
Landlock grants execute access to the CLI and the stock ELF interpreter. A
kernel seccomp notification releases only the trusted launcher's initial exec.
Once that notification is answered, the launcher closes the listener. Later
exec calls, including direct invocation of the interpreter on another binary,
are denied.
The task gets `Read`, `Edit` and `Write` in its working directories. Shell,
network tools, subagents, hooks, plugins, connectors and persisted CLI sessions
are disabled. The Bash policy disallows fallback to unsandboxed commands.
The prompt includes a bounded listing of regular files and directories at the
checkout root in a delimited JSON data block. It omits hidden names, protected
paths and symlinks.
Host-configured validation still runs in its offline worker scope. By default
the CLI has read-only access to the two standard Linux sign-in and account-state
files if present. With `--claude-config-dir`, the CLI gets read-only access to
the existing `.credentials.json` in the selected directory. File tools deny the
sign-in paths, and the launcher inherits no credentials from the shell. Renew
any stale sign-in locally in Claude Code using the same configuration directory.
[Local deployment](local-deployment.md)

The launch shim consumes the bounded vendor stream in memory and emits the
normalized result. Neither readiness output nor the provider transcript is
stored in task state. Unsupported versions, missing terminals, duplicate
terminals and malformed frames cannot publish a result.

[Programmatic usage](https://code.claude.com/docs/en/headless) ·
[CLI reference](https://code.claude.com/docs/en/cli-reference) ·
[Authentication](https://code.claude.com/docs/en/authentication) ·
[Network requirements](https://code.claude.com/docs/en/network-config) ·
[Landlock network rules](https://docs.kernel.org/6.8/userspace-api/landlock.html) ·
[Linux seccomp filters](https://docs.kernel.org/userspace-api/seccomp_filter.html)

## Operator-controlled smoke test

After explicit approval, run from the owner's execution account and installed
package environment. Use the chosen mode. This example explicitly selects
Standard.

```sh
python -m agentset_mobile claude-smoke --network-mode standard \
  --executable "$(command -v claude)"
```

A Strict smoke uses the same `--egress` and `--address-control` options as the
Strict queue worker.

The command creates an isolated synthetic repository with `example.txt`
containing `alpha`. The task asks Claude to change the single line to
`agentset-smoke` and return its structured result. The command checks the exact
published patch and its digest, and verifies the source checkout still contains
`alpha`. A successful run reports the CLI version and the verified patch.

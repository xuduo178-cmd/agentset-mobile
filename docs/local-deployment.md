# Local deployment

This setup runs an HTTP listener and a worker on one Ubuntu host. Run both under the account that owns the project repositories and the supported native CLI sign-ins. The listener binds only to IPv4 loopback. An owner-managed private HTTPS entry point is required for pairing from a phone.

~~~sh
python3.12 -m venv .venv
. .venv/bin/activate
python -m pip install .

umask 077
mkdir -p state/runtime
export AGENTSET_DATABASE="$PWD/state/service.sqlite3"
export AGENTSET_RUNTIME="$PWD/state/runtime"
export AGENTSET_ORIGIN="https://phone.example.test"
export AGENTSET_PROJECT_REPO="/path/to/approved-repository"
~~~

Register a committed repository and save the printed project ID. To run Claude Code followed by a read-only Codex review, repeat the `--agent` option as described in the [Codex guide](codex.md).

~~~sh
python -m agentset_mobile operator --database "$AGENTSET_DATABASE" \
  add-project --name "Example project" --repository "$AGENTSET_PROJECT_REPO" \
  --baseline-ref refs/heads/main --agent claude_code

python -m agentset_mobile --port 8000 --database "$AGENTSET_DATABASE" \
  --origin "$AGENTSET_ORIGIN" --host-label "Example host"
~~~

Use `curl --fail http://localhost:8000/healthz` for local liveness. Set `AGENTSET_ORIGIN` to the actual, exact HTTPS scheme, hostname and port before inviting the phone. Configure the private proxy to forward that origin to the loopback listener while preserving the original `Host` and `Origin`. Require a browser-trusted certificate and limit tailnet access to approved devices and TCP ports. Bound connection and handshake time, request bodies and concurrent connections at the proxy. Use private Serve only. The API uses device credentials and disregards forwarded identity headers. [Tailscale Serve documentation](https://tailscale.com/docs/features/tailscale-serve)

In another terminal, use the same environment and start the worker for the registered project. This example explicitly selects Standard. In Standard the agent can reach unrestricted network destinations and filesystem and process restrictions still apply. Choose the appropriate command and supported native executable for the project. [Claude Code worker](claude-code.md) · [Codex worker and serial policy](codex.md)

~~~sh
export CLAUDE_NATIVE="/path/to/native/claude"
python -m agentset_mobile claude-worker --network-mode standard \
  --database "$AGENTSET_DATABASE" --runtime "$AGENTSET_RUNTIME" \
  --executable "$CLAUDE_NATIVE"
~~~

If the host account's existing Claude Code login uses a custom configuration
directory, add `--claude-config-dir /absolute/path/to/claude-config` to the
`claude-worker` command or the worker service's `ExecStart`. Use the directory
that contains `.credentials.json`. Use the same option for `claude-smoke`.
For `codex-worker` or `codex-smoke`, set it alongside `--claude-executable`.
Omit it to use Claude's default login location.

The worker sets `CLAUDE_CONFIG_DIR` for the scoped Claude CLI. The CLI can read
the existing credential file in place. The app exposes only readiness to paired
devices. The worker cannot save refreshed credentials in the directory. If the
login goes stale, renew it in Claude Code under the same host account and
configuration directory. If `claude-smoke` reports `AGENT_AUTH_REQUIRED`, check
the configured path and whether Claude is signed in there.

On the host, issue a short-lived invite and approve the exact ID the phone shows. Open the expected private HTTPS origin on the phone and enter the invite. Pairing is complete after selecting **检查批准**. [Device grants, reclaim and revocation](private-api.md)

~~~sh
python -m agentset_mobile operator --database "$AGENTSET_DATABASE" invite --grant PROJECT_ID
python -m agentset_mobile operator --database "$AGENTSET_DATABASE" pending
python -m agentset_mobile operator --database "$AGENTSET_DATABASE" approve PAIRING_ID
~~~

The phone displays intake, coordinator and project agent status separately. An operation is only saved on the phone until it shows a host receipt. Wait for the receipt before closing the phone if prompt delivery is important. Keep the same database and runtime across ordinary restarts. Stop each foreground process with Ctrl+C. Decommission an entry point through the private proxy and revoke device access with the local operator command before retiring the service.

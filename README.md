# Agentset Mobile

Agentset Mobile is a phone-first task runner for coding agents on an owner's Ubuntu host. The code includes a private phone API, a SQLite project registry and task queue, and a host coordinator with Claude Code and Codex adapters.

## Run locally

With Python 3.12, create a virtual environment and install the package from a checkout.

```sh
python3.12 -m venv .venv
. .venv/bin/activate
python -m pip install .
python -m agentset_mobile
```

The server listens on IPv4 loopback on port 8000. From a second terminal, use `curl http://127.0.0.1:8000/healthz` to check that it responds. Liveness mode starts with an empty directory. To configure the private API and manage devices from the host, see the [local operator guide](docs/private-api.md).

From the checkout, with the same environment active, run the tests with `python -m unittest discover -s tests -v`. The store tests use temporary SQLite databases and Git repositories.

See the [coordinator and containment notes](docs/coordinator.md) for the host execution boundary and local containment tests. The host worker and smoke commands are documented in the [Claude Code guide](docs/claude-code.md) and the [Codex guide](docs/codex.md).

## Specification and licenses

See the [v1 specification](docs/spec/README.md) for the planned product. The core is [MIT licensed](LICENSE). The pinned dependencies in [pyproject.toml](pyproject.toml) are [Uvicorn](https://pypi.org/project/uvicorn/0.54.0/), [Click](https://pypi.org/project/click/8.5.1/), and the [Flit build backend](https://pypi.org/project/flit-core/4.2.0/) under BSD-3-Clause, and [h11](https://pypi.org/project/h11/0.16.0/) under MIT.

The store uses Python's standard-library `sqlite3` module and the system Git CLI. SQLite is public domain, and Git is GPL-2.0-only. [SQLite copyright](https://www.sqlite.org/copyright.html) · [Git license](https://git-scm.com/about#free-and-open-source)

[Local deployment](docs/local-deployment.md) · [Phone migration](docs/phone-migration.md) · [Release checks](docs/release-checks.md)

## Continuous integration

The workflow in `.github/workflows/ci.yml` runs on a GitHub-hosted `ubuntu-latest`
runner by default, so forks and pull requests work without extra setup. To use a
self-hosted runner, set the `CI_RUNNER` repository variable to its runner label.

## Security

Report security issues privately as described in [SECURITY.md](SECURITY.md).

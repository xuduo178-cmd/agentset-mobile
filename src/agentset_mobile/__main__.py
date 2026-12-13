import argparse
import os
from pathlib import Path
import subprocess

import uvicorn

from ._claude_operator import (
    add_claude_parsers, add_codex_parsers, codex_adapters, operator_adapter, run_smoke, run_worker,
)
from ._operator import add_operator_parser, open_local_store, run_operator
from .app import PrivateAPI, app
from .store import BaselineUnavailable, StoreError
from .workspace import WorkspaceError


def main():
    parser = argparse.ArgumentParser(description="Run the local Agentset Mobile service.")
    parser.add_argument("--port", type=int, default=8000, help="HTTP port (default: 8000)")
    parser.add_argument("--database", type=Path, help="SQLite file inside a private directory")
    parser.add_argument("--origin", help="Exact HTTPS origin allowed by the private API")
    parser.add_argument("--host-label", default="Agentset Mobile", help="Label shown to paired devices")
    subparsers = parser.add_subparsers(dest="command")
    add_operator_parser(subparsers)
    add_claude_parsers(subparsers)
    add_codex_parsers(subparsers)
    args = parser.parse_args()

    os.umask(0o077)
    try:
        if args.command == "claude-worker":
            run_worker(open_local_store(args.database), args.runtime, {"claude_code": operator_adapter(args)})
            return
        if args.command == "claude-smoke":
            raise SystemExit(run_smoke({"claude_code": operator_adapter(args)}))
        if args.command == "codex-worker":
            run_worker(open_local_store(args.database), args.runtime, codex_adapters(args))
            return
        if args.command == "codex-smoke":
            adapters = codex_adapters(args)
            first = run_smoke({"codex": adapters["codex"]})
            second = run_smoke(adapters, review=True) if len(adapters) == 2 else 0
            raise SystemExit(first or second)
        if args.command == "operator":
            run_operator(open_local_store(args.database), args)
            return
        if (args.database is None) != (args.origin is None):
            parser.error("Provide both --database and --origin to enable the private API.")
        application = app if args.database is None else PrivateAPI(
            open_local_store(args.database), origin=args.origin, host_label=args.host_label,
        )
    except StoreError as error:
        parser.error(error.code)
    except (BaselineUnavailable, ValueError, WorkspaceError) as error:
        parser.error(str(error))
    except (OSError, subprocess.SubprocessError):
        parser.error("The local operation could not be completed.")

    uvicorn.run(
        application,
        host="127.0.0.1",
        port=args.port,
        http="h11",
        ws="none",
        lifespan="off",
        proxy_headers=False,
        access_log=False,
        h11_max_incomplete_event_size=16 * 1024,
    )


if __name__ == "__main__":
    main()

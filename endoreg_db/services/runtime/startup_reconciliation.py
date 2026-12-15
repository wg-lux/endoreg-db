"""Adapt process entrypoint information for startup reconciliation admission."""

import os
import sys
from pathlib import Path

from endoreg_db import endoreg_rust_backend as native


def should_run_startup_reconciliation(argv: list[str] | None = None) -> bool:
    """Run recovery only for server-style entrypoints."""
    argv = argv or sys.argv
    executable = Path(argv[0]).name if argv else ""
    command = argv[1] if len(argv) > 1 else None
    return native.startup_reconciliation_allowed(
        executable, command, "PYTEST_CURRENT_TEST" in os.environ
    )

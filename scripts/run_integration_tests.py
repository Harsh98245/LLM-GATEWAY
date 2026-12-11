"""Run the integration tests against the docker stack (`make test-integration`).

Waits for the gateway to be ready, then runs `pytest -m integration`. Start the stack first
with `make up`. Everything runs on the fake provider.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def main() -> int:
    """Wait for /readyz, then run the integration-marked tests; returns pytest's exit code."""
    url = os.environ.get("GATEWAY_URL", "http://127.0.0.1:8000")
    wait = subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "wait_for_gateway.py"), url], check=False
    )
    if wait.returncode != 0:
        print("start the stack first: make up", file=sys.stderr)
        return wait.returncode
    cmd = [sys.executable, "-m", "pytest", "tests/integration", "-m", "integration", "-q"]
    return subprocess.run(cmd, cwd=ROOT, check=False).returncode


if __name__ == "__main__":
    sys.exit(main())

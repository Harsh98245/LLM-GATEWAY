"""Wait until the gateway answers /readyz (used by `make up`)."""

from __future__ import annotations

import sys
import time
import urllib.error
import urllib.request

URL = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8000"
TIMEOUT_S = 180


def main() -> int:
    """Poll /readyz until it returns 200 or the timeout passes."""
    deadline = time.monotonic() + TIMEOUT_S
    while time.monotonic() < deadline:
        try:
            with urllib.request.urlopen(f"{URL}/readyz", timeout=3) as r:  # noqa: S310 (fixed local URL)
                if r.status == 200:
                    print(f"gateway ready at {URL}")
                    print("  API docs:   http://127.0.0.1:8000/docs")
                    print("  Grafana:    http://127.0.0.1:3000  (admin, password in .env)")
                    print("  Jaeger:     http://127.0.0.1:16686")
                    print("  Prometheus: http://127.0.0.1:9090")
                    return 0
        except (urllib.error.URLError, ConnectionError, TimeoutError):
            pass
        time.sleep(2)
    print(f"gateway not ready after {TIMEOUT_S}s; see `docker compose logs gateway`")
    return 1


if __name__ == "__main__":
    sys.exit(main())

"""Create .env from .env.example with fresh random secrets (never overwrites an existing .env)."""

from __future__ import annotations

import secrets
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BOOTSTRAP_TEAMS = ["platform-admin", "support-app", "public-demo", "loadtest", "ratelimit-demo"]


def new_api_key() -> str:
    """Return a key in the gateway format lgw_<8 hex prefix>_<secret>."""
    return f"lgw_{secrets.token_hex(4)}_{secrets.token_urlsafe(24)}"


def main() -> int:
    """Write .env if it does not exist yet."""
    env_path = ROOT / ".env"
    if env_path.exists():
        print(".env already exists; leaving it unchanged.")
        return 0
    template = (ROOT / ".env.example").read_text(encoding="utf-8")
    keys = ";".join(f"{team}={new_api_key()}" for team in BOOTSTRAP_TEAMS)
    replacements = {
        "GATEWAY_JWT_SECRET=replace-with-a-long-random-string": (
            f"GATEWAY_JWT_SECRET={secrets.token_urlsafe(48)}"
        ),
        "GATEWAY_BOOTSTRAP_KEYS=": f"GATEWAY_BOOTSTRAP_KEYS={keys}",
        "GRAFANA_ADMIN_PASSWORD=replace-me": f"GRAFANA_ADMIN_PASSWORD={secrets.token_urlsafe(12)}",
    }
    for old, new in replacements.items():
        template = template.replace(old, new, 1)
    env_path.write_text(template, encoding="utf-8")
    (ROOT / ".local").mkdir(exist_ok=True)
    print("Created .env with random local secrets (gitignored). Keys stay on this machine.")
    return 0


if __name__ == "__main__":
    sys.exit(main())

"""Tear down an AWS tier with `terraform destroy` (`make destroy`).

Asks which tier, makes you type its name, then runs `terraform destroy` in that folder,
which shows the plan and asks once more. Nothing is destroyed without both confirmations.
The bootstrap stack (state bucket, ECR, deploy role) is never destroyed by this script.
"""

from __future__ import annotations

import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TIERS = ("lean", "standard")


def main() -> int:
    """Interactive teardown of one tier."""
    terraform = shutil.which("terraform")
    if terraform is None:
        print("terraform is not on PATH", file=sys.stderr)
        return 1
    tier = input(f"Tier to destroy {TIERS}: ").strip()
    if tier not in TIERS:
        print("unknown tier; nothing done")
        return 1
    folder = ROOT / "infra" / "terraform" / tier
    if not (folder / ".terraform").exists():
        print(f"{folder} is not initialised (terraform init -backend-config=backend.hcl)")
        return 1
    if tier == "standard":
        print(
            "standard has deletion protection: set deletion_protection = false, apply, then rerun."
        )
    typed = input(f"Type '{tier}' to destroy every resource in that tier: ").strip()
    if typed != tier:
        print("confirmation did not match; nothing done")
        return 1
    return subprocess.run([terraform, "destroy"], cwd=folder, check=False).returncode


if __name__ == "__main__":
    sys.exit(main())

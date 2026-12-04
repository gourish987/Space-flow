"""Create a demo database with accounts, resources and SYNTHETIC history.

Usage:  python scripts/seed_demo.py [--db spaceflow.db] [--weeks 6]
"""

import argparse
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from spaceflow.demo import seed_demo  # noqa: E402
from spaceflow.service import SpaceFlowService  # noqa: E402


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default=os.environ.get("SPACEFLOW_DB", "spaceflow.db"))
    ap.add_argument("--weeks", type=int, default=6)
    args = ap.parse_args()
    if Path(args.db).exists():
        sys.exit(f"{args.db} already exists; delete it first to reseed.")
    info = seed_demo(SpaceFlowService(args.db, os.environ.get("SPACEFLOW_SECRET", "dev-only-secret")), args.weeks)
    print(f"Seeded {args.db}: tenant {info['tenant_id']}, {info['resources']} resources, "
          f"{info['synthetic_requests']} synthetic requests")
    for role, email in info["accounts"].items():
        print(f"  {role:<7} {email}  password: {info['password']}")


if __name__ == "__main__":
    main()

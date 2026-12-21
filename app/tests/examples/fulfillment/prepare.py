"""Package the four unchanged exports as the center's JSON sample."""

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent


def arguments():
    return {
        "source_mode": "sample",
        "batch": "DEMO-12",
        "as_of": "2026-12-20",
        "tables": {
            name: (ROOT / f"{name}.csv").read_bytes().decode("utf-8")
            for name in ("orders", "inventory", "shipments", "returns")
        },
    }


if __name__ == "__main__":
    json.dump(arguments(), sys.stdout, ensure_ascii=True, indent=2)
    print()

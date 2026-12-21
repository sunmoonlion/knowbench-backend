"""Package the four unchanged exports as the center's JSON sample."""

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent


def arguments(*, packs=False):
    inventory = ROOT / "packs" if packs else ROOT
    return {
        "source_mode": "sample",
        "stock_format": "packs-v2" if packs else "each-v1",
        "batch": "DEMO-12",
        "as_of": "2026-12-20",
        "tables": {
            name: (folder / f"{name}.csv").read_bytes().decode("utf-8")
            for name, folder in (
                ("orders", ROOT),
                ("inventory", inventory),
                ("shipments", ROOT),
                ("returns", ROOT),
            )
        },
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--packs", action="store_true", help="核对整包与散件库存导出")
    json.dump(
        arguments(packs=parser.parse_args().packs),
        sys.stdout,
        ensure_ascii=True,
        indent=2,
    )
    print()

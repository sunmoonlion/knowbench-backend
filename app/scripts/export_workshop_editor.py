"""Lock KnowLab's candidate editor to the KnowBench request and reply schemas."""

import argparse
import hashlib
import json
import sys
from pathlib import Path

from pydantic import TypeAdapter

BASE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BASE))

from app.domain.workbench.workshop_editor import (  # noqa: E402
    EditorCommand,
    EditorReply,
)


def encoded(value):
    return (
        json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
        + "\n"
    )


def export(consumer: Path, *, check: bool):
    schema = {
        "request": TypeAdapter(EditorCommand).json_schema(),
        "response": EditorReply.model_json_schema(mode="serialization"),
    }
    name = "workshop-editor-v1"
    lock = {
        "provider": "knowbench-backend",
        "contract": name,
        "schema_sha256": hashlib.sha256(encoded(schema).encode()).hexdigest(),
    }
    outputs = {
        BASE / "contracts" / f"{name}.lock.json": json.dumps(lock, indent=2) + "\n",
        consumer / "app/domain/knowbots" / f"{name}.generated.json": encoded(
            {**lock, **schema}
        ),
    }
    for path, content in outputs.items():
        if check:
            if not path.exists() or path.read_bytes() != content.encode():
                raise SystemExit(f"Regenerate {path}")
        else:
            path.write_bytes(content.encode())


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--consumer", type=Path, required=True)
    parser.add_argument("--check", action="store_true")
    args = parser.parse_args()
    export(args.consumer, check=args.check)

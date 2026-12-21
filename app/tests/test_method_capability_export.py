"""Check the provider and the authoring copy without rewriting either repository."""

import shutil
import subprocess
import sys
from pathlib import Path


def test_check_rejects_stale_model_schema_and_lock_without_repair(tmp_path):
    root = Path(__file__).resolve().parents[1]
    for relative in (
        "app/domain/workbench/method_capabilities.py",
        "scripts/export_method_capabilities.py",
    ):
        path = tmp_path / relative
        path.parent.mkdir(parents=True)
        shutil.copyfile(root / relative, path)
    schema = tmp_path / "contracts/method-capabilities-v1.json"
    schema.parent.mkdir()
    consumer = tmp_path / "consumer"
    models = consumer / "app/domain/knowbots"
    models.mkdir(parents=True)
    command = [
        sys.executable,
        "-IB",
        str(tmp_path / "scripts/export_method_capabilities.py"),
        "--consumer",
        str(consumer),
    ]
    subprocess.run(command, check=True)
    assert schema.read_bytes() == (root / "contracts" / schema.name).read_bytes()
    check = [*command, "--check"]
    subprocess.run(check, check=True)
    for output in (
        models / "managed_capabilities_generated.py",
        models / "managed-capabilities-v1.lock.json",
        schema,
    ):
        original = output.read_bytes()
        output.write_bytes(original + b"\n")
        result = subprocess.run(check, capture_output=True, text=True)
        assert result.returncode and output.name in result.stderr
        assert output.read_bytes() == original + b"\n"
        output.write_bytes(original)

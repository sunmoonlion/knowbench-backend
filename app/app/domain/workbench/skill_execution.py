"""Installed package entrypoints and public execution receipts."""

import base64
from copy import deepcopy
from pathlib import PurePosixPath

from app.domain.workbench.script_contract_generated import ScriptArguments
from app.domain.workbench.script_io import arguments_file

_RUNNABLE = (".py", ".sh", ".js", ".mjs", ".cjs")
_WARN_SUFFIXES = _RUNNABLE + (
    ".exe",
    ".bat",
    ".cmd",
    ".ps1",
    ".ts",
    ".vbs",
    ".com",
    ".dll",
    ".rb",
    ".jar",
    ".wasm",
)


def script_warnings(files: list[dict]) -> list[str]:
    """Both import and switch-back show potentially executable files, even if unsupported."""
    return sorted(
        f["path"]
        for f in files
        if f["path"].startswith("scripts/")
        or f["path"].lower().endswith(_WARN_SUFFIXES)
    )


def is_script_path(path: str) -> bool:
    return PurePosixPath(path).suffix in _RUNNABLE


def script_tool(asset: dict) -> dict | None:
    paths = [
        f["path"] for f in asset["detail"].get("files", []) if is_script_path(f["path"])
    ]
    if not paths:
        return None
    schema = ScriptArguments.model_json_schema()
    schema["properties"]["path"]["enum"] = paths
    return {
        "name": "skill_run",
        "description": f"Run an installed script from {asset['name']} in an isolated cloud container. "
        "Python 3, Bash and Node.js are available; network, credentials and local project files are not. "
        "The working directory is the package root. Named inputs are files in SUNMOON_INPUT_DIR. Choose a material text rendition or an accepted step output field from this conversation; step fields are JSON files. Each file is at most 512 KiB, all business inputs at most 2 MiB. Write artifacts under outputs/. "
        "Execution is limited to 30 seconds, 256 MiB and 512 KiB of returned files. Do not assume extra dependencies are installed.",
        "inputSchema": schema,
    }


def execution_input(asset: dict, arguments: dict, resources: dict[str, bytes]) -> dict:
    detail = asset["detail"]
    return {
        **ScriptArguments.model_validate(arguments).model_dump(exclude={"inputs"}),
        "files": [
            {
                "path": f["path"],
                "sha256": f["sha256"],
                "data_base64": base64.b64encode(resources[f["path"]]).decode("ascii"),
            }
            for f in detail["files"]
        ],
    }


def public_result(result, call_id: str):
    result = deepcopy(result)
    if isinstance(result, dict):
        for index, artifact in enumerate(result.get("artifacts", [])):
            artifact.pop("data_base64", None)
            artifact["download_url"] = (
                f"/api/workbench/capability-calls/{call_id}/artifacts/{index}"
            )
    return result


def observed_status(call: dict) -> str:
    """Show an elapsed approval immediately, even while the worker is offline."""
    if call["status"] == "awaiting_approval" and (
        call.get("business_decision") or {}
    ).get("status") in ("expired", "cancelled"):
        return "expired"
    return call["status"]


def _view_origin(call, origin):
    view = {
        k: origin[k] for k in ("call_id", "result_label", "verified_at", "valid_until")
    }
    steps = call.get("browser_steps") or []
    # Absence of later steps alone is not evidence of a stop or a changed page.
    view["entry_changed"] = bool(
        call["status"] == "failed"
        and origin["entry_digest"]
        and [(s["event"], s["step"]) for s in steps]
        == [("claimed", 0), ("navigate", 1), ("request", 1), ("response", 1)]
        and len({s["generation"] for s in steps}) == 1
        and steps[-1]["proof"]
        and steps[-1]["proof"] != origin["entry_digest"]
    )
    return view


def public_call(call: dict) -> dict:
    from app.domain.workbench.call_approval import approval_preview

    if call["detail"].get("execution_kind") == "formal_method_model":
        # Formal results have their own typed, size-limited projection.
        call = {**call, "detail": {**call["detail"], "result": None}}
    copy = deepcopy(call)
    from app.domain.workbench.upstream_capacity import queue_control

    copy["status"] = observed_status(call)
    if control := queue_control(call):
        copy["queue_control"] = control
    if turn := copy["detail"].pop("program_turn", None):
        detail = copy["detail"]
        detail.pop("runtime")
        detail.pop("program_epoch")
        token = detail.pop("approval_token")
        detail["review"] = {
            **({"skill": turn["skill"]} if "skill" in turn else {}),
            "turn_id": turn["invocation"]["turn_id"],
            "destination": turn["destination"],
            "arguments": detail.pop("arguments"),
            "approval_token": token if copy["status"] == "awaiting_approval" else "",
        }
    if copy["detail"].get("execution_kind") in ("formal_script", "registry_script"):
        quote = copy["detail"]["script_quote"]
        executor = quote.pop("executor_digest", None)
        if "payment" not in quote or not executor:
            # A signed historical snapshot cannot authorize a new funding choice.
            quote["payment"] = "recorded"
            if decision := copy.get("business_decision"):
                decision["options"] = [o for o in decision["options"] if o == "decline"]
    if copy["detail"].get("business_approval_ref"):
        copy["detail"]["approval_token"] = (
            ""  # No pending question for an already approved call.
        )
    if origin := copy["detail"].pop("view_basis", None):
        copy["detail"]["view_origin"] = _view_origin(copy, origin)
    preview = approval_preview(call)
    if preview:
        copy["detail"]["approval"] = preview
    for key in (
        "read_scope_key",
        "read_scope_until",
        "read_revoked_at",
        "read_withdrawal_id",
        "origin_read_revoked_at",
    ):
        copy.pop(key, None)
    for key in (
        "skill_basis",
        "script_executor_digest",
        "program_image",
        "business_approval_ref",
        "script_cleanup_pending",
        "read_offer_key",
        "read_offer_until",
        "read_approval_id",
        "read_approval_until",
    ):
        copy["detail"].pop(key, None)
    if copy["detail"].get("execution_kind") == "formal_script":
        for key in ("extraction_event", "runtime", "selection_revision"):
            copy["detail"].pop(key, None)
    copy["detail"].pop("function_arguments", None)
    copy["detail"].pop("registered_source_owner", None)
    copy["detail"].pop("invocation", None)  # Host identity is internal evidence.
    copy["detail"].pop("operation", None)  # Reviewed policy snapshot is internal.
    copy["detail"].pop("access", None)  # Frozen method permission is internal evidence.
    copy["detail"].pop(
        "formal_host", None
    )  # Persisted host context, never model provenance.
    copy["detail"].pop(
        "artifact_read_digest", None
    )  # Resource scope is shown on its approval.
    copy["detail"].pop("authorization", None)  # Exact-action permission evidence.
    copy["detail"].pop("formal_method", None)  # Private frozen method provenance.
    copy["detail"].pop("formal_probe", None)  # Verified candidate model provenance.
    for field in (
        "kind",
        "origin",
        "call_key",
        "parent_call_id",
        "task_id",
        "attempt_id",
        "registration_id",
        "registration_digest",
    ):
        copy.pop(field, None)
    copy["detail"]["source_asset_id"] = copy["source_asset_id"]
    copy["detail"]["connection_id"] = copy["connection_id"]
    copy["detail"]["result"] = public_result(
        copy["detail"].get("result"), str(copy["id"])
    )
    if copy["detail"].get("execution_kind") == "formal_instruction":
        quote = copy["detail"]["instruction_quote"]
        copy["detail"]["instruction_quote"] = {
            **{key: quote[key] for key in ("provider", "model", "currency", "maximum")},
            "destination": quote["base_url"] + "/responses",
        }
    return copy


def method_script_input(asset, draft, arguments, resources, *, bound_source=None):
    from app.domain.workbench.formal_execution import direct_procedure, validate_values
    from app.domain.workbench.skill_package import skill_manifest_digest

    procedure = direct_procedure(draft)
    source = bound_source or draft.source
    if (
        source is None
        or source.kind != "skill_script"
        or (
            asset["kind"] != "skill"
            or asset["status"] != "active"
            or str(asset["id"]) != str(source.asset_id)
            or asset["revision"] != source.asset_revision
            or skill_manifest_digest(asset["detail"]["files"]) != source.digest
        )
    ):
        raise ValueError("The installed script package changed")
    validate_values(procedure.inputs, arguments)
    payload = execution_input(asset, {"path": source.entry}, resources)
    payload["inputs"] = [arguments_file(arguments)]
    return payload

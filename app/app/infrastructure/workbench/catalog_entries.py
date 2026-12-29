"""Version 1 of the private search projection. No credentials, files, schemas or code."""

from __future__ import annotations

import hashlib
import json
from unicodedata import normalize


def fold(value: str) -> str:
    return normalize("NFKC", value).strip().casefold()


def terms(name: str, purpose: str) -> list[str]:
    return [fold(name), fold(purpose[:1000])]


def _pin(tool):
    # Same admitted fields as an MCP ToolRegistration. A pin cannot grant access.
    descriptor = {
        k: tool[k] for k in ("name", "inputSchema", "outputSchema") if k in tool
    }
    descriptor["description"] = tool.get("description", "")
    return hashlib.sha256(
        json.dumps(
            descriptor,
            sort_keys=True,
            ensure_ascii=False,
            separators=(",", ":"),
            allow_nan=False,
        ).encode()
    ).hexdigest()


def entry(kind: str, name: str, detail: dict) -> str | None:
    if kind == "skill":
        source = detail.get("source")
        origin = (
            (source["repository"] + "/" + source["path"]).rstrip("/")
            + " · "
            + source["commit"][:12]
            if source
            else None
        )
        title = detail.get("display_name") or name
        purpose = detail.get("description", "")[:240]
        row = dict(
            title=title,
            purpose=purpose,
            version=detail.get("version"),
            origin=origin,
            imported=detail.get("imported_from"),
            platform=detail.get("platform"),
            sha=detail.get("digest"),
            needs=[
                {
                    k: v
                    for k, v in req.items()
                    if k in ("url", "name", "connection_id", "descriptor_digest")
                }
                for req in detail.get("tool_requirements", [])
            ],
            terms=[fold(title), fold(purpose), fold(origin or "")],
        )
    elif (
        kind == "connection"
        and (detail.get("oauth") or {}).get("protocol", "mcp") == "mcp"
    ):
        account = detail.get("account_label", "")
        row = dict(
            account=account,
            terms=[fold(name), fold(account)],
            url=detail.get("url"),
            service=detail.get("service_id"),
            revision=detail.get("service_revision"),
            auth=detail.get("auth"),
            provider=(detail.get("oauth") or {}).get("provider_id"),
            location=(detail.get("paired") or {}).get("location"),
            paired=bool(detail.get("paired")),
            pins={tool["name"]: _pin(tool) for tool in detail.get("tools", [])},
        )
    else:
        return None
    return json.dumps(row, ensure_ascii=False)

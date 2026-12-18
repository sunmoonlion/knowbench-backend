"""Versioned envelope for a single account. Asset rows carry only a reference."""

import json
from dataclasses import dataclass, field
from uuid import UUID, uuid4

from cryptography.fernet import InvalidToken

from app.domain.workbench.capabilities import CapabilityError, digest


@dataclass(frozen=True)
class Credential:
    ref: UUID
    ciphertext: str = field(repr=False)


def authority(owner, connection, detail, ref):
    return digest(
        [
            str(owner),
            str(connection),
            str(ref),
            detail["auth"],
            detail.get("service_id"),
            detail.get("service_revision"),
            detail["url"],
            detail.get("oauth"),
            *([detail["bearer_subject"]] if detail.get("bearer_subject") else []),
        ]
    )


def validate(detail, value):
    if detail.get("auth") == "bearer":
        if isinstance(value, str) and value:
            return value
    elif detail.get("auth") == "oauth":
        info = detail.get("oauth") or {}
        if (
            isinstance(value, dict)
            and value.get("access")
            and "refresh" in value
            and value.get("binding")
            and "expires" in value
            and info.get("account_id")
            and info.get("issuer")
            and info.get("provider_id")
            and isinstance(info.get("scopes"), list)
        ):
            return value
    raise CapabilityError("Invalid connection credential")


def seal(cipher, owner, connection, detail, value, *, ref=None):
    if cipher is None:
        raise CapabilityError("Credential storage is unavailable")
    ref = ref or uuid4()
    data = {
        "version": 1,
        "authority": authority(owner, connection, detail, ref),
        "value": validate(detail, value),
    }
    return Credential(
        ref, cipher.encrypt(json.dumps(data, allow_nan=False).encode()).decode()
    )


def unseal(cipher, owner, connection, detail, stored):
    if cipher is not None:
        try:
            data = json.loads(cipher.decrypt(stored.ciphertext.encode()))
            if (
                isinstance(data, dict)
                and data.get("version") == 1
                and data.get("authority")
                == authority(owner, connection, detail, stored.ref)
            ):
                return validate(detail, data.get("value"))
        except (InvalidToken, ValueError, UnicodeError, TypeError):
            pass
    raise CapabilityError("The connection credential is unavailable or has changed")

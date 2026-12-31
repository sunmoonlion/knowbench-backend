"""Author selection against versioned provider records."""

from uuid import uuid4

import pytest
from sqlalchemy import text
from test_service_function_publication_db import CONTRACT
from test_source_licenses import license_record
from test_workbench_ledger_db import db as db

from app.application.workbench.formal_methods import FormalMethods
from app.domain.workbench.capabilities import CapabilityError
from app.domain.workbench.formal_method_admission_generated import FormalMethodSource
from app.domain.workbench.service_functions import FunctionRevision, ServiceFunction
from app.infrastructure.workbench.repository import WorkbenchRepository
from app.infrastructure.workbench.service_functions import register_revision


def revision(provider="knowbase", version=None, *, name="query_facts", **changes):
    if version is None:
        version = 2 if name in ("query_facts", "query_metric", "read_facts") else 1
    return FunctionRevision.build(
        provider,
        name,
        version,
        ServiceFunction.model_validate(CONTRACT | {"operation": name} | changes),
    )


def input_listing_revision():
    return revision(
        name="list_inputs",
        required_permissions=["inputs.list"],
        scenes=["step", "native"],
        input_schema={
            "type": "object",
            "oneOf": [{"required": ["run"]}, {"required": ["session"]}],
            "properties": {
                "run": {"type": "string"},
                "session": {"type": "string"},
                "scope": {"enum": ["run"]},
            },
        },
    )


def material_read_revision():
    return revision(
        name="read_input",
        scenes=["native", "step"],
        required_permissions=["inputs.read"],
        input_schema={
            "type": "object",
            "properties": {
                "scope": {"enum": ["run"]},
                "run": {"type": "string"},
                "session": {"type": "string"},
                "material_id": {"type": "string"},
                "version_no": {"type": "integer"},
                "what": {"type": "string"},
                "existing_only": {"type": "boolean"},
                "offset": {"type": "integer"},
                "page_from": {"type": "integer"},
                "page_to": {"type": "integer"},
            },
            "required": ["material_id", "what"],
        },
        output_schema={"type": "object", "required": ["source"]},
    )


def pin(r):
    return {
        "kind": "service_function",
        "source": r.provider,
        "entry": r.name,
        "version": str(r.version),
        "digest": r.digest,
    }


async def test_author_requires_an_incubation_registration_and_exact_current_license(db):
    owner = uuid4()
    first = revision()
    other = revision("knowfeed")
    native = revision(version=3, scenes=["native"])
    granted = [
        license_record(pin(r), record_id=f"test-{i}")
        for i, r in enumerate((first, other, native))
    ]
    async with db() as s:
        repo = WorkbenchRepository(s)
        for r in (first, native):
            await register_revision(s, r)
        async with s.begin():
            for actor, subject in ((owner, "author"), (uuid4(), "other")):
                await s.execute(
                    text(
                        "INSERT INTO auth_user(id,issuer,subject,roles,scopes) VALUES (:id,'test',:subject,'[]','[]')"
                    ),
                    dict(id=actor, subject=subject),
                )
        methods = FormalMethods(repo, source_licenses=granted)
        assert (await methods.sources("other"))["items"] == []
        [source] = (await methods.sources("author"))["items"]
        assert pin(first).items() <= source.items()
        parsed = FormalMethodSource.model_validate(source)
        async with repo.transaction():
            assert await methods._source(str(owner), "author", parsed)
        revoked = FormalMethods(
            repo, source_licenses=[granted[0].model_copy(update={"status": "revoked"})]
        )
        assert (await revoked.sources("author"))["items"] == []
        async with repo.transaction():
            with pytest.raises(CapabilityError):
                await revoked._source(str(owner), "author", parsed)

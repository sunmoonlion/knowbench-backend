import json
from uuid import uuid4


def fields(program):
    contract = program.program_contract
    launch = contract.entrypoint.model_dump(exclude={"path"})
    if "bindings" in launch:
        launch["bindings"] = [
            dict(field=key, target=value) for key, value in launch["bindings"].items()
        ]
    return dict(
        launch=launch,
        filename=None,
        manual=[
            "name",
            "purpose",
            "input_schema",
            "output_schema",
            "dependencies",
            "entrypoint_path",
            "python_version",
        ],
        name=program.name,
        content=program.content,
        purpose=contract.purpose,
        input_schema=json.dumps(contract.input_schema),
        output_schema=json.dumps(contract.output_schema),
        entrypoint_path=contract.entrypoint.path,
        python_version=contract.environment.version,
        dependencies="\n".join(contract.environment.dependencies),
    )


def decision(snapshot, action="register"):
    return dict(
        revision=snapshot["revision"],
        stamp=snapshot["stamp"],
        operation_id=str(uuid4()),
        action=action,
    )

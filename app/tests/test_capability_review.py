from copy import deepcopy

from scripts.capability_bundle import bundle, review


def test_review_matches_both_uses_of_a_receipt_and_its_removed_property():
    current = bundle()
    assert not review(current, current)
    changed = deepcopy(current)
    del changed["$defs"]["ProgramDefaultReceipt"]["properties"]["operation_id"]
    get = "GET /workbench/method-skill-center/program-defaults/{operation}"
    del changed["operations"][get]
    lines = review(current, changed)
    assert "- operations." + get in lines
    assert "- ProgramDefaultReceipt.properties.operation_id" in lines
    assert "  " + get + " (response ProgramDefaultReceipt)" in lines
    assert (
        "  PUT /workbench/method-skill-center/program-defaults (response ProgramDefaultReceipt)"
        in lines
    )


def test_nested_environment_change_lists_calls_without_crossing_same_named_types():
    current = bundle()
    changed = deepcopy(current)
    changed["$defs"]["ProgramEnvironment"]["properties"]["runtime"]["description"] = (
        "new"
    )
    lines = review(current, changed)
    assert any(
        "environment-request" in line and "ProgramEnvironmentRequest" in line
        for line in lines
    )
    # The account preview and the catalog preview have different fields.
    preview = current["models"]["ConnectionPreview"]["$ref"].removeprefix("#/$defs/")
    assert "connection_id" in current["$defs"][preview]["properties"]
    assert any(
        name != preview
        and name.endswith("ConnectionPreview")
        and "services" in schema["properties"]
        for name, schema in current["$defs"].items()
    )


def test_review_distinguishes_a_required_field_from_a_change_of_default():
    before = {
        "operations": {},
        "models": {},
        "$defs": {
            "Choice": {
                "required": ["id", "allow"],
                "properties": {"allow": {"default": True}},
            }
        },
    }
    after = deepcopy(before)
    choice = after["$defs"]["Choice"]
    choice["required"].remove("allow")
    choice["properties"]["allow"]["default"] = 1
    assert review(before, after) == [
        "~ Choice.properties.allow.default  true -> 1",
        "- Choice.required.allow",
    ]

"""OpenAPI output must not drift with Python's HTTP status reason phrases."""

from copy import deepcopy
from typing import Any
from unittest.mock import patch

from fastapi import FastAPI

from spm_api.main import create_app


def test_openapi_stabilizes_generic_422_description_only() -> None:
    schema: dict[str, Any] = {
        "paths": {
            "/one": {
                "get": {
                    "responses": {
                        "200": {"description": "OK"},
                        "422": {
                            "description": "Unprocessable Content",
                            "content": {"application/json": {"schema": {"type": "object"}}},
                        },
                        "503": {"description": "Unavailable"},
                    }
                },
                "post": {"responses": {"422": {"description": "Invalid transaction"}}},
                "parameters": [{"name": "id"}],
            },
            "/two": {
                "get": {"responses": {"422": {"description": "Unprocessable Entity"}}},
                "delete": {"responses": {"400": {"description": "Unprocessable Content"}}},
            },
        },
        "info": {"title": "Synthetic schema"},
    }
    expected = deepcopy(schema)
    expected["paths"]["/one"]["get"]["responses"]["422"]["description"] = "Unprocessable Entity"
    app = create_app()
    with patch.object(FastAPI, "openapi", return_value=schema):
        assert app.openapi() == expected
        assert app.openapi() == expected


def test_executable_contract_has_the_canonical_validation_description() -> None:
    schema = create_app().openapi()
    responses = [
        operation["responses"]["422"]
        for path in schema["paths"].values()
        for operation in path.values()
        if isinstance(operation, dict) and "422" in operation.get("responses", {})
    ]
    assert responses
    assert all(response["description"] != "Unprocessable Content" for response in responses)
    assert any(response["description"] == "Unprocessable Entity" for response in responses)

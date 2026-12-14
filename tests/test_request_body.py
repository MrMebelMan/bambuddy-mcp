"""Tests for how JSON request bodies are exposed and sent.

Each test parses a small OpenAPI spec into tools and executes one against a
mocked server, checking the exact body that goes over the wire.
"""

import json

import httpx
import pytest
import respx
from httpx import Response

from bambuddy_mcp.http import execute_api_call
from bambuddy_mcp.openapi import parse_openapi_to_tools

BASE = "http://test.local:8000"


def _json_op(operation_id: str, schema: dict, required: bool = True) -> dict:
    return {
        "operationId": operation_id,
        "tags": ["test"],
        "parameters": [
            {
                "name": "printer_id",
                "in": "path",
                "required": True,
                "schema": {"type": "integer"},
            }
        ],
        "requestBody": {
            "required": required,
            "content": {"application/json": {"schema": schema}},
        },
    }


@pytest.fixture
def tools() -> dict:
    spec = {
        "paths": {
            # A bare list body, like Bambuddy's skip-objects endpoint.
            "/api/v1/printers/{printer_id}/skip": {
                "post": _json_op(
                    "skip_api_v1_printers__printer_id__skip_post",
                    {
                        "type": "array",
                        "items": {"type": "integer"},
                        "title": "Object Ids",
                    },
                )
            },
            # A free-form object body (dict[str, Any] in FastAPI).
            "/api/v1/printers/{printer_id}/settings": {
                "put": _json_op(
                    "settings_api_v1_printers__printer_id__settings_put",
                    {"type": "object", "additionalProperties": True},
                )
            },
            # An optional free-form body.
            "/api/v1/printers/{printer_id}/poke": {
                "post": _json_op(
                    "poke_api_v1_printers__printer_id__poke_post",
                    {"type": "object", "additionalProperties": True},
                    required=False,
                )
            },
            # A DELETE that takes a JSON body, plus a query parameter.
            "/api/v1/printers/{printer_id}/profiles": {
                "delete": {
                    **_json_op(
                        "drop_api_v1_printers__printer_id__profiles_delete",
                        {"$ref": "#/components/schemas/Drop"},
                    ),
                    "parameters": [
                        {
                            "name": "printer_id",
                            "in": "path",
                            "required": True,
                            "schema": {"type": "integer"},
                        },
                        {
                            "name": "force",
                            "in": "query",
                            "schema": {"type": "boolean"},
                        },
                    ],
                }
            },
            # A model body, flattened into arguments; one field is named body.
            "/api/v1/printers/{printer_id}/note": {
                "post": _json_op(
                    "note_api_v1_printers__printer_id__note_post",
                    {"$ref": "#/components/schemas/Note"},
                )
            },
        },
        "components": {
            "schemas": {
                "Drop": {
                    "type": "object",
                    "properties": {"slot_id": {"type": "integer"}},
                    "required": ["slot_id"],
                },
                "Note": {
                    "type": "object",
                    "properties": {
                        "title": {"type": "string"},
                        "body": {"type": "string"},
                    },
                    "required": ["title"],
                },
            }
        },
    }
    return {t["name"]: t for t in parse_openapi_to_tools(spec)}


async def _sent_body(config, tool_def: dict, arguments: dict, method: str):
    """Execute the tool against a mock and return (result, sent JSON body)."""
    route = respx.request(method, url__startswith=BASE).mock(
        return_value=Response(200, json={"ok": True})
    )
    async with httpx.AsyncClient() as client:
        result = await execute_api_call(config, tool_def, arguments, client)
    if not route.called:
        return result, None
    content = route.calls[0].request.content
    return result, json.loads(content) if content else None


class TestWrappedBodySchema:
    def test_list_body_is_wrapped(self, tools):
        tool = tools["skip"]
        assert tool["body_param"] == "body"
        assert tool["input_schema"]["properties"]["body"]["type"] == "array"
        assert tool["input_schema"]["required"] == ["printer_id", "body"]

    def test_free_form_object_is_wrapped(self, tools):
        assert tools["settings"]["body_param"] == "body"

    def test_optional_body_is_not_required(self, tools):
        assert tools["poke"]["body_param"] == "body"
        assert "body" not in tools["poke"]["input_schema"]["required"]

    def test_model_body_is_flattened(self, tools):
        tool = tools["note"]
        assert tool["body_param"] is None
        assert set(tool["input_schema"]["properties"]) == {
            "printer_id",
            "title",
            "body",
        }


class TestWrappedBodySent:
    @respx.mock
    async def test_list_body_sent_bare(self, config, tools):
        result, sent = await _sent_body(
            config, tools["skip"], {"printer_id": 1, "body": [576]}, "POST"
        )
        assert sent == [576]
        assert '"ok": true' in result[0].text
        assert respx.calls[0].request.url == f"{BASE}/api/v1/printers/1/skip"

    @respx.mock
    async def test_empty_list_still_sent(self, config, tools):
        _, sent = await _sent_body(
            config, tools["skip"], {"printer_id": 1, "body": []}, "POST"
        )
        assert sent == []

    @respx.mock
    async def test_free_form_object_sent_bare(self, config, tools):
        _, sent = await _sent_body(
            config,
            tools["settings"],
            {"printer_id": 1, "body": {"enabled": True}},
            "PUT",
        )
        assert sent == {"enabled": True}

    @respx.mock
    async def test_optional_body_omitted(self, config, tools):
        _, sent = await _sent_body(config, tools["poke"], {"printer_id": 1}, "POST")
        assert sent is None

    @respx.mock
    async def test_unexpected_args_rejected_without_request(self, config, tools):
        result, _ = await _sent_body(
            config, tools["skip"], {"printer_id": 1, "object_ids": [576]}, "POST"
        )
        assert not respx.calls
        assert "Unexpected arguments: object_ids" in result[0].text

    @respx.mock
    async def test_model_body_field_named_body_kept(self, config, tools):
        _, sent = await _sent_body(
            config,
            tools["note"],
            {"printer_id": 1, "title": "t", "body": "text"},
            "POST",
        )
        assert sent == {"title": "t", "body": "text"}


class TestDeleteWithBody:
    @respx.mock
    async def test_delete_body_sent_as_json(self, config, tools):
        _, sent = await _sent_body(
            config,
            tools["drop"],
            {"printer_id": 1, "slot_id": 3, "force": True},
            "DELETE",
        )
        assert sent == {"slot_id": 3}
        assert respx.calls[0].request.url.params["force"] == "true"

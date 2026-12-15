import json
from pathlib import Path
from types import SimpleNamespace

import httpx
from fastmcp import Client
from starlette.testclient import TestClient

from canvas_reader.server import build_mcp, create_app, is_owner

LEGACY = {
    "canvas_status",
    "list_courses",
    "get_modules",
    "get_course_assignments",
    "get_assignment_details",
    "get_announcements",
    "get_schedule",
    "list_course_files",
    "get_file_metadata",
    "read_canvas_file",
    "academic_brief",
    "academic_snapshot",
}


async def test_tool_contract_and_read_annotations(settings, client):
    mcp = build_mcp(settings, client=client)
    async with Client(mcp) as session:
        tools = await session.list_tools()
        arguments = json.loads((Path(__file__).parent / "fixtures/legacy_arguments.json").read_text())
        assert LEGACY <= {x.name for x in tools}
        assert len(tools) >= 33
        for tool in tools:
            assert tool.annotations.read_only_hint is True
            assert tool.annotations.destructive_hint is False
            if tool.name in arguments:
                legacy = arguments[tool.name]
                assert legacy.keys() <= tool.input_schema["properties"].keys()
                assert set(tool.input_schema.get("required", [])) == {
                    name for name, argument in legacy.items() if argument["required"]
                }
        file_tool = next(x for x in tools if x.name == "read_canvas_file")
        assert {"file_id", "max_chars", "max_bytes", "cursor", "start_page"} <= file_tool.input_schema[
            "properties"
        ].keys()
        assert file_tool.input_schema["required"] == ["file_id"]
        status = await session.call_tool("canvas_status", {})
        assert status.structured_content["data"]["id"] == 17
        assert json.loads(status.content[0].text)["name"] == "Test Student"


async def test_errors_never_include_upstream_secrets(settings, client, respx_mock):
    respx_mock.get("https://canvas.example.edu/api/v1/files/1").mock(
        return_value=httpx.Response(403, text="SECRET")
    )
    async with Client(build_mcp(settings, client=client)) as session:
        value = await session.call_tool("get_file_metadata", {"file_id": 1})
        assert value.structured_content["status"] == "forbidden"
        assert "SECRET" not in str(value)


def test_missing_secrets_fail_closed(settings):
    with TestClient(create_app(settings)) as session:
        assert session.get("/health").json()["status"] == "setup_required"
        assert session.post("/mcp", json={"method": "tools/list"}).status_code == 503


def test_only_verified_numeric_github_owner_passes():
    assert is_owner(SimpleNamespace(claims={"sub": "4242"}), 4242)
    assert not is_owner(SimpleNamespace(claims={"sub": "1", "login": "owner-login"}), 4242)
    assert not is_owner(None, 4242)


def test_oauth_discovery_and_unauthenticated_rejection(settings):
    from cryptography.fernet import Fernet

    configured = settings.model_copy(
        update={
            "github_client_id": "test-client",
            "github_client_secret": __import__("pydantic").SecretStr("test-secret"),
            "public_url": "https://reader.example.com",
            "storage_encryption_key": __import__("pydantic").SecretStr(Fernet.generate_key().decode()),
        }
    )
    with TestClient(create_app(configured), base_url="https://reader.example.com") as session:
        metadata = session.get("/.well-known/oauth-authorization-server").json()
        assert "S256" in metadata["code_challenge_methods_supported"]
        response = session.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
        assert response.status_code == 401
        assert "resource_metadata" in response.headers["www-authenticate"]

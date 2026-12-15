import io
import json
import socket
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpcore
import httpx
import pytest
from fastmcp import Client

from canvas_reader.errors import ReaderError
from canvas_reader.network import PublicNetworkBackend
from canvas_reader.server import OwnerGitHubProvider, build_mcp
from canvas_reader.service import Reader

BASE = "https://canvas.example.edu/api/v1"


async def test_dns_backend_connects_only_to_validated_ip(monkeypatch):
    import asyncio

    async def resolve(*args, **kwargs):
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("8.8.8.8", 443))]

    monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", resolve)
    backend = PublicNetworkBackend()
    backend.delegate = SimpleNamespace(connect_tcp=AsyncMock(return_value="stream"))
    assert await backend.connect_tcp("canvas.example.edu", 443, timeout=2) == "stream"
    assert backend.delegate.connect_tcp.call_args.args == ("8.8.8.8", 443)

    async def private(*args, **kwargs):
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", 443))]

    monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", private)
    with pytest.raises(httpcore.ConnectError):
        await backend.connect_tcp("canvas.example.edu", 443)


async def test_owner_provider_rejects_valid_non_owner_token(monkeypatch):
    from fastmcp.server.auth.providers.github import GitHubProvider

    monkeypatch.setattr(
        GitHubProvider, "verify_token", AsyncMock(return_value=SimpleNamespace(claims={"sub": "99"}))
    )
    provider = OwnerGitHubProvider.__new__(OwnerGitHubProvider)
    provider.owner_id = 4242
    assert await provider.verify_token("opaque-test-token") is None


async def test_captions_include_transcript_text(client, respx_mock):
    def response(request):
        assert {"content", "webvtt_content"} <= set(request.url.params.get_list("include[]"))
        return httpx.Response(200, json=[{"id": 1, "content": "Existing transcript", "locale": "en"}])

    respx_mock.get(BASE + "/media_objects/m-123/media_tracks").mock(side_effect=response)
    data = await Reader(client).get_media("m-123")
    assert data["data"]["tracks"][0]["content"] == "Existing transcript"


async def test_new_quiz_uses_assignment_id_and_own_submission(client, respx_mock):
    respx_mock.get("https://canvas.example.edu/api/quiz/v1/courses/1/quizzes/22").mock(
        return_value=httpx.Response(200, json={"id": "22", "instructions": "Read this"})
    )
    respx_mock.get(BASE + "/courses/1/assignments/22/submissions/self").mock(
        return_value=httpx.Response(
            200, json={"user_id": 17, "score": 4, "submission_comments": [{"comment": "Feedback"}]}
        )
    )
    data = await Reader(client).get_quiz(1, 22, "new")
    assert data["data"]["my_submission"]["score"] == 4 and data["complete"]


async def test_legacy_calls_keep_observed_fields_and_names(settings, client, respx_mock):
    fixture = json.loads((Path(__file__).parent / "fixtures/legacy_shapes.json").read_text())
    fixture.update(json.loads((Path(__file__).parent / "fixtures/legacy_extensions.json").read_text()))
    assignment = {
        "id": 2,
        "name": "Fixture",
        "submission_types": ["online_text_entry"],
        "submission": {
            "workflow_state": "unsubmitted",
            "submitted_at": None,
            "late": False,
            "missing": False,
        },
    }
    respx_mock.get(BASE + "/courses").mock(
        return_value=httpx.Response(
            200,
            json=[
                {
                    "id": 1,
                    "name": "Fixture",
                    "workflow_state": "available",
                    "term": {"id": 1, "name": "Term", "start_at": None, "end_at": None},
                }
            ],
        )
    )
    respx_mock.get(BASE + "/courses/1/assignments").mock(return_value=httpx.Response(200, json=[assignment]))
    respx_mock.get(BASE + "/courses/1/assignments/2").mock(return_value=httpx.Response(200, json=assignment))
    respx_mock.get(BASE + "/courses/1/modules").mock(return_value=httpx.Response(200, json=[]))
    respx_mock.get(BASE + "/courses/1/files").mock(
        return_value=httpx.Response(
            200, json=[{"id": 7, "filename": "fixture.pdf", "content-type": "application/pdf"}]
        )
    )
    respx_mock.get(BASE + "/files/7").mock(
        return_value=httpx.Response(200, json={"id": 7, "filename": "fixture.pdf"})
    )
    respx_mock.get(BASE + "/announcements").mock(
        return_value=httpx.Response(
            200,
            json=[
                {
                    "id": 3,
                    "context_code": "course_1",
                    "title": "Update",
                    "posted_at": "2026-09-14T00:00:00Z",
                    "message": "Update body",
                    "author": {"id": 4, "display_name": "Instructor"},
                    "html_url": "https://canvas.example.edu/courses/1/discussion_topics/3",
                }
            ],
        )
    )
    respx_mock.get(BASE + "/calendar_events").mock(
        return_value=httpx.Response(
            200,
            json=[
                {
                    "id": "assignment_2",
                    "title": "Fixture",
                    "type": "assignment",
                    "start_at": None,
                    "end_at": None,
                    "context_code": "course_1",
                    "assignment": {
                        **assignment,
                        "due_at": None,
                        "points_possible": 10,
                        "submission_types": ["online_text_entry"],
                    },
                    "html_url": "https://canvas.example.edu/courses/1/assignments/2",
                }
            ],
        )
    )
    from canvas_reader.documents import Documents

    monkey_read = AsyncMock(return_value={"file_id": 7, "text": "Fixture document", "truncated": False})
    from unittest.mock import patch

    with patch.object(Documents, "read", monkey_read):
        async with Client(build_mcp(settings, client=client)) as session:
            calls = {
                "canvas_status": {},
                "list_courses": {},
                "get_modules": {"course_id": 1},
                "get_course_assignments": {"course_id": 1},
                "get_assignment_details": {"course_id": 1, "assignment_id": 2},
                "get_announcements": {"course_ids": [1]},
                "get_schedule": {"course_ids": [1]},
                "list_course_files": {"course_id": 1},
                "get_file_metadata": {"file_id": 7},
                "read_canvas_file": {"file_id": 7},
                "academic_brief": {},
                "academic_snapshot": {},
            }
            for name, args in calls.items():
                data = (await session.call_tool(name, args)).structured_content
                assert "data" in data, (name, data)
                if name in fixture and name != "read_canvas_file":
                    assert_contract_fields(fixture[name], data["data"], name)
                if name == "get_schedule":
                    assert data["data"][0]["course_id"] == 1
                    assert data["data"][0]["assignment"]["url"].endswith("/assignments/2")
                if name == "list_course_files":
                    assert data["data"][0]["content_type"] == "application/pdf"


def assert_contract_fields(shape, value, path="response"):
    if isinstance(shape, dict) and "array" in shape:
        assert isinstance(value, list), path
        if value and shape["array"] is not None:
            assert_contract_fields(shape["array"], value[0], path + "[0]")
    elif isinstance(shape, dict):
        assert isinstance(value, dict) and shape.keys() <= value.keys(), path
        for key, child in shape.items():
            assert_contract_fields(child, value[key], path + "." + key)


async def test_mcp_page_image_result(settings, client, monkeypatch):
    from PIL import Image

    from canvas_reader.documents import Documents

    stream = io.BytesIO()
    Image.new("RGB", (8, 8), "white").save(stream, "PNG")
    monkeypatch.setattr(
        Documents,
        "render",
        AsyncMock(
            return_value=(
                stream.getvalue(),
                {"data": {"page": 1}, "source_url": "https://canvas.example.edu/files/7#page=1"},
            )
        ),
    )
    async with Client(build_mcp(settings, client=client)) as session:
        data = await session.call_tool("render_canvas_file_page", {"file_id": 7})
        assert any(x.type == "image" for x in data.content)
        assert data.structured_content["data"]["page"] == 1


async def test_locked_file_never_returns_cached_bytes(client, respx_mock, monkeypatch):
    from canvas_reader.documents import Documents

    docs = Documents(client)
    respx_mock.get(BASE + "/files/7").mock(
        return_value=httpx.Response(
            200, json={"id": 7, "url": "https://canvas.example.edu/files/7/download", "locked_for_user": True}
        )
    )
    with pytest.raises(ReaderError) as error:
        await docs.source(7)
    assert error.value.code == "locked"
    await docs.close()


def test_secret_setup_never_follows_canvas_redirects(tmp_path, respx_mock, monkeypatch):
    import runpy
    import sys

    prompts = iter(["https://canvas.example.edu", "4242", "https://reader.example.com", "client-id"])
    secrets = iter(["github-secret", "canvas-secret"])
    monkeypatch.setattr("builtins.input", lambda *args: next(prompts))
    monkeypatch.setattr("getpass.getpass", lambda *args: next(secrets))
    destination = tmp_path / ".env"
    monkeypatch.setattr(sys, "argv", ["configure.py", "--output", str(destination)])
    respx_mock.get(BASE + "/users/self/profile").mock(
        return_value=httpx.Response(302, headers={"Location": "https://evil.test/profile"})
    )
    external = respx_mock.get("https://evil.test/profile").mock(
        return_value=httpx.Response(200, json={"id": 17})
    )
    configure = runpy.run_path("scripts/configure.py")
    with pytest.raises(SystemExit) as error:
        configure["main"]()
    assert "authentication failed" in str(error.value)
    assert not external.called and not destination.exists()

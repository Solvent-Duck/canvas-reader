import httpx
import pytest

from canvas_reader.errors import ReaderError

BASE = "https://canvas.example.edu"


async def test_pagination_empty_pages_and_resume_query(client, respx_mock):
    path = "/api/v1/courses/1/pages"

    def respond(request):
        page = request.url.params.get("page", "1")
        assert request.url.params.get("search_term") == "sample"
        if page == "1":
            return httpx.Response(
                200,
                json=[{"id": x} for x in range(100)],
                headers={"Link": f'<{BASE}{path}?page=2&search_term=sample>; rel="next"'},
            )
        if page == "2":
            return httpx.Response(
                200, json=[], headers={"Link": f'<{BASE}{path}?page=3&search_term=sample>; rel="next"'}
            )
        return httpx.Response(200, json=[{"id": x} for x in range(100, 151)])

    respx_mock.get(BASE + path).mock(side_effect=respond)
    items, cursor = [], None
    for _ in range(10):
        page = await client.page(path, {"search_term": "sample"}, limit=31, cursor=cursor)
        items += page["data"]
        cursor = page["next_cursor"]
        if not cursor:
            break
    assert [x["id"] for x in items] == list(range(151))
    assert page["complete"]


@pytest.mark.parametrize(
    "url",
    [
        "https://example.com/api/v1/courses",
        "http://canvas.example.edu/api/v1/courses",
        "/api/v1/courses/1/modules/1/items/1/done",
        "/api/v1/courses/1/assignments/2/submissions/19",
        "/api/v1/courses?as_user_id=2",
        "/api/v1/courses/1/pages/%2e%2e",
        "/api/v1/accounts/1/users",
        "https://canvas.example.edu.evil.com/api/v1/courses",
        "/api/v1/courses/1/pages/a%2fb",
    ],
)
def test_reject_unreviewed_endpoints(client, url):
    with pytest.raises(ReaderError):
        client.validate_url(url)


async def test_owner_binding(client, respx_mock):
    respx_mock.get(BASE + "/api/v1/users/self/profile").mock(
        return_value=httpx.Response(200, json={"id": 18})
    )
    with pytest.raises(ReaderError, match="configured account"):
        await client.get("/api/v1/courses")


async def test_read_conversation_explicitly_preserves_unread(client, respx_mock):
    def respond(request):
        assert request.method == "GET"
        assert request.url.params["auto_mark_as_read"] == "false"
        return httpx.Response(200, json={"id": 1, "workflow_state": "unread"})

    respx_mock.get(BASE + "/api/v1/conversations/1").mock(side_effect=respond)
    await client.get("/api/v1/conversations/1?auto_mark_as_read=true", {"auto_mark_as_read": "true"})


async def test_initial_post_and_secret_redaction(client, respx_mock):
    respx_mock.get(BASE + "/api/v1/courses/1/discussion_topics/2/view").mock(
        return_value=httpx.Response(403, text="require_initial_post token=test-secret")
    )
    with pytest.raises(ReaderError) as error:
        await client.get("/api/v1/courses/1/discussion_topics/2/view")
    assert error.value.code == "initial_post_required"
    assert "test-secret" not in str(error.value)


async def test_foreign_pagination_rejected(client, respx_mock):
    respx_mock.get(BASE + "/api/v1/courses").mock(
        return_value=httpx.Response(
            200, json=[], headers={"Link": '<https://127.0.0.1/api/v1/courses>; rel="next"'}
        )
    )
    with pytest.raises(ReaderError):
        await client.page("/api/v1/courses")


async def test_partial_failure_keeps_continuation(client, respx_mock):
    def respond(request):
        if request.url.params.get("page"):
            return httpx.Response(403)
        return httpx.Response(
            200, json=[{"id": 1}], headers={"Link": f'<{BASE}/api/v1/courses?page=2>; rel="next"'}
        )

    respx_mock.get(BASE + "/api/v1/courses").mock(side_effect=respond)
    response = await client.page("/api/v1/courses")
    assert response["data"] == [{"id": 1}]
    assert not response["complete"] and response["next_cursor"]
    assert response["error"]["status"] == "forbidden"


async def test_retry_throttling(client, respx_mock, monkeypatch):
    async def no_sleep(*args):
        pass

    monkeypatch.setattr("canvas_reader.client.asyncio.sleep", no_sleep)
    route = respx_mock.get(BASE + "/api/v1/courses").mock(
        side_effect=[
            httpx.Response(429, headers={"Retry-After": "0"}),
            httpx.Response(503),
            httpx.Response(200, json=[]),
        ]
    )
    assert await client.get("/api/v1/courses") == []
    assert route.call_count == 3


def test_cursor_scope_tampering(client):
    cursor = client.cursors.encode("a", {"offset": 2})
    assert client.cursors.decode(cursor, "a") == {"offset": 2}
    with pytest.raises(ReaderError):
        client.cursors.decode(cursor, "b")
    with pytest.raises(ReaderError):
        client.cursors.decode(cursor[:-4] + "evil", "a")

import httpx
import pytest

from canvas_reader.content import normalize_html, sanitize
from canvas_reader.errors import ReaderError
from canvas_reader.service import Reader

BASE = "https://canvas.example.edu/api/v1"


async def test_master_document_resolves_missing_inline_items(client, respx_mock):
    respx_mock.get(BASE + "/courses/101/modules").mock(
        return_value=httpx.Response(200, json=[{"id": 2, "items_count": 1, "items": []}])
    )
    respx_mock.get(BASE + "/courses/101/modules/2/items").mock(
        return_value=httpx.Response(
            200,
            json=[{"id": 202, "type": "Page", "page_url": "master-document", "title": "Master Document"}],
        )
    )
    respx_mock.get(BASE + "/courses/101/pages/master-document").mock(
        return_value=httpx.Response(
            200,
            json={
                "page_id": 3,
                "body": '<h1>Ticket Three</h1><p>Instructions</p><a href="/courses/101/files/7/download?verifier=secret">PDF</a>',
            },
        )
    )
    data = await Reader(client).read_canvas_url("https://canvas.example.edu/courses/101/modules/items/202")
    assert data["module_item"]["page_url"] == "master-document"
    assert "# Ticket Three" in data["content"]["data"]["body_content"]["text"]
    assert data["content"]["data"]["body_content"]["attachments"][0]["file_id"] == 7
    assert "secret" not in str(data)


async def test_thread_merge_nested_deleted_and_pagination(client, respx_mock):
    prefix = BASE + "/groups/5/discussion_topics/2"
    respx_mock.get(prefix).mock(return_value=httpx.Response(200, json={"id": 2, "user_can_see_posts": True}))
    respx_mock.get(prefix + "/view").mock(
        return_value=httpx.Response(
            200,
            json={
                "participants": [{"id": 8, "display_name": "Visible Author"}],
                "view": [
                    {
                        "id": 1,
                        "user_id": 8,
                        "message": "old",
                        "replies": [
                            {
                                "id": 2,
                                "user_id": 8,
                                "message": "reply",
                                "replies": [{"id": 3, "deleted": True, "message": "removed"}],
                            }
                        ],
                    }
                ],
                "new_entries": [
                    {"id": 1, "user_id": 8, "message": "edited"},
                    {
                        "id": 4,
                        "parent_id": 2,
                        "message": "new",
                        "replies": [{"id": 5, "message": "new nested reply"}],
                    },
                ],
            },
        )
    )
    reader = Reader(client)
    one = await reader.list_discussion_entries("group", 5, 2, limit=2)
    two = await reader.list_discussion_entries("group", 5, 2, limit=3, cursor=one["next_cursor"])
    assert [x["id"] for x in one["data"] + two["data"]] == [1, 2, 3, 4, 5]
    assert one["data"][0]["message"] == "edited"
    assert one["data"][1]["parent_id"] == 1
    assert "message" not in two["data"][0]
    assert two["data"][2]["parent_id"] == 4
    assert two["complete"]


async def test_anonymous_thread_does_not_join_identity(client, respx_mock):
    prefix = BASE + "/courses/1/discussion_topics/2"
    respx_mock.get(prefix).mock(return_value=httpx.Response(200, json={"anonymous_state": "full_anonymity"}))
    respx_mock.get(prefix + "/view").mock(
        return_value=httpx.Response(
            200,
            json={
                "participants": [{"id": 8, "display_name": "Identity"}],
                "view": [{"id": 1, "user_id": 8, "message": "anonymous"}],
            },
        )
    )
    entry = (await Reader(client).list_discussion_entries("course", 1, 2))["data"][0]
    assert "user_id" not in entry and "author" not in entry


async def test_initial_post_stops_before_view(client, respx_mock):
    respx_mock.get(BASE + "/courses/1/discussion_topics/2").mock(
        return_value=httpx.Response(200, json={"require_initial_post": True, "user_can_see_posts": False})
    )
    with pytest.raises(ReaderError) as error:
        await Reader(client).list_discussion_entries("course", 1, 2)
    assert error.value.code == "initial_post_required"


async def test_closed_assignment_still_readable(client, respx_mock):
    respx_mock.get(BASE + "/courses/1/assignments/2").mock(
        return_value=httpx.Response(
            200,
            json={
                "id": 2,
                "description": "Visible instructions",
                "locked_for_user": True,
                "lock_info": {"can_view": True},
            },
        )
    )
    assert (await Reader(client).get_assignment_details(1, 2))["description"] == "Visible instructions"


async def test_quiz_filters_other_submissions_and_reports_question_denial(client, respx_mock):
    prefix = BASE + "/courses/1/quizzes/2"
    respx_mock.get(prefix).mock(return_value=httpx.Response(200, json={"id": 2, "description": "Quiz"}))
    respx_mock.get(prefix + "/questions").mock(return_value=httpx.Response(403))
    respx_mock.get(prefix + "/submissions").mock(
        return_value=httpx.Response(
            200, json={"quiz_submissions": [{"id": 3, "user_id": 17}, {"id": 4, "user_id": 99}]}
        )
    )
    data = await Reader(client).get_quiz(1, 2, include_questions=True)
    assert data["data"]["my_submissions"] == [{"id": 3, "user_id": 17}]
    assert not data["complete"] and data["warnings"][0]["status"] == "forbidden"


async def test_search_continues_beyond_first_page_and_reports_coverage(client, respx_mock):
    prefix = BASE + "/courses/1/pages"
    respx_mock.get(prefix).mock(
        return_value=httpx.Response(
            200, json=[{"page_id": x, "title": f"Topic {x}", "url": f"topic-{x}"} for x in range(55)]
        )
    )
    respx_mock.get(prefix + "/topic-54").mock(return_value=httpx.Response(200, json={"body": "needle"}))
    for x in range(54):
        respx_mock.get(prefix + f"/topic-{x}").mock(return_value=httpx.Response(200, json={"body": "hay"}))
    reader = Reader(client)
    one = await reader.search_canvas_content("course", 1, "needle", ["pages"], include_body=True)
    assert not one["data"] and not one["complete"] and one["next_cursor"]
    two = await reader.search_canvas_content(
        "course", 1, "needle", ["pages"], include_body=True, cursor=one["next_cursor"]
    )
    assert two["data"][0]["title"] == "Topic 54" and two["complete"]
    assert len(one["searched"]) + len(two["searched"]) == 55


async def test_external_tool_and_personal_access_boundary(client):
    reader = Reader(client)
    data = await reader.read_canvas_url("https://bc.vitalsource.com/materials")
    assert data["status"] == "external"
    with pytest.raises(ReaderError):
        await reader.list_files("user", 99)


def test_html_preserves_structure_and_strips_secrets():
    content = normalize_html(
        "<h1>Title</h1><ul><li>One</li></ul><table><tr><th>A</th></tr><tr><td>B</td></tr></table>"
        '<pre><code>x = 1</code></pre><script>alert(1)</script><img src="/files/7/preview?verifier=SECRET" alt="Diagram">'
    )
    assert "# Title" in content["text"] and "- One" in content["text"]
    assert "x = 1" in content["text"] and "alert" not in content["text"]
    assert content["attachments"][0]["file_id"] == 7
    assert "SECRET" not in str(content)
    assert "SECRET" not in str(sanitize({"url": "https://canvas.example.edu/files/7?verifier=SECRET"}))

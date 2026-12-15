"""Explicitly invoked read-only smoke checks. Prints statuses and counts, never course/message content."""

import argparse
import asyncio
import json

from canvas_reader.client import CanvasClient
from canvas_reader.config import Settings
from canvas_reader.documents import Documents
from canvas_reader.errors import ReaderError
from canvas_reader.service import Reader


async def main(args):
    settings = Settings()
    client = CanvasClient(settings)
    reader, documents = Reader(client), Documents(client)
    checks = []

    async def check(name, operation):
        try:
            value = await operation
            checks.append({"check": name, "status": "pass"})
            return value
        except ReaderError as error:
            checks.append({"check": name, "status": error.code})
        except (TimeoutError, AssertionError):
            checks.append({"check": name, "status": "failed"})

    await check("identity", reader.canvas_status())

    def skip(name, flag):
        checks.append({"check": name, "status": "needs_" + flag})

    async def module_item_page():
        page = await reader.read_module_item(args.course_id, args.module_item_id)
        assert page["module_item"]["type"] == "Page"
        assert page["content"]["complete"] and page["content"]["data"].get("body")
        return page

    async def discussion():
        cursor, count = None, 0
        for _ in range(100):
            page = await reader.list_discussion_entries(
                "course", args.course_id, args.topic_id, cursor=cursor
            )
            count += len(page["data"])
            cursor = page["next_cursor"]
            if not cursor:
                assert page["complete"]
                return count
        raise AssertionError("Discussion incomplete")

    if args.module_item_id:
        await check("module_item_page", module_item_page())
    else:
        skip("module_item_page", "module_item_id")
    if args.topic_id:
        await check("discussion_all_visible_replies", discussion())
    else:
        skip("discussion_all_visible_replies", "topic_id")
    if args.assignment_id:
        await check("submission_feedback", reader.get_my_submission(args.course_id, args.assignment_id))
    else:
        skip("submission_feedback", "assignment_id")

    async def inbox():
        conversations = await reader.list_conversations(limit=1)
        if not conversations["data"]:
            raise ReaderError("no_fixture", "No Inbox fixture is available.")
        before = conversations["data"][0]
        after = await reader.get_conversation(before["id"])
        reread = await reader.get_conversation(before["id"])
        assert before["workflow_state"] == after["data"]["workflow_state"] == reread["data"]["workflow_state"]

    await check("inbox_read_state_preserved", inbox())
    for label, file_id in (("native_pdf", args.pdf_file_id), ("scanned_pdf", args.scan_file_id)):
        if file_id:
            await check(label, documents.read(file_id))
            await check(label + "_image", documents.render(file_id))
        else:
            skip(label, "file_id")
    await documents.close()
    await client.close()
    print(
        json.dumps(
            {"checks": checks, "client_oauth_and_visual_interpretation": "verify_in_your_mcp_client"},
            indent=2,
        )
    )
    return 0 if all(x["status"] == "pass" for x in checks) else 1


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--course-id", type=int, required=True)
    parser.add_argument("--module-item-id", type=int, help="a module item that is a Canvas Page")
    parser.add_argument("--topic-id", type=int, help="a discussion topic in the course")
    parser.add_argument("--assignment-id", type=int, help="an assignment with your submission")
    parser.add_argument("--pdf-file-id", type=int)
    parser.add_argument("--scan-file-id", type=int)
    raise SystemExit(asyncio.run(main(parser.parse_args())))

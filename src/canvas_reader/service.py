import json
from datetime import UTC, datetime, timedelta
from urllib.parse import quote, unquote, urlsplit

from .client import CanvasClient
from .config import CANVAS_ORIGIN
from .content import enrich, normalize_html, public_url, result, sanitize
from .errors import ReaderError


def positive(value: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ReaderError("invalid_input", "Canvas identifiers must be positive integers.")
    return value


def context(kind: str, identifier: int) -> str:
    if kind not in {"course", "group", "user"}:
        raise ReaderError("invalid_input", "context_type must be course, group, or user.")
    return f"/api/v1/{kind}s/{positive(identifier)}"


def page_slug(value: str) -> str:
    if not value or any(c in unquote(value) for c in ("/", "\\", "\x00")) or unquote(value) in {".", ".."}:
        raise ReaderError("invalid_input", "Use the page_url slug returned by Canvas.")
    return quote(unquote(value), safe="")


class Reader:
    def __init__(self, client: CanvasClient):
        self.client = client

    async def listing(self, path, params=None, *, limit=50, cursor=None, list_key=None):
        page = await self.client.page(path, params, limit=limit, cursor=cursor, list_key=list_key)
        return result([enrich(x) if isinstance(x, dict) else x for x in page.pop("data")], **page)

    async def canvas_status(self):
        user = await self.client.get("/api/v1/users/self/profile")
        return {k: user.get(k) for k in ("id", "name", "short_name", "time_zone")}

    async def list_courses(self, include_concluded=False):
        params = [("include[]", "term"), ("include[]", "total_scores"), ("enrollment_type", "student")]
        if not include_concluded:
            params.append(("enrollment_state", "active"))
        courses = await self.client.all("/api/v1/courses", params)
        out = []
        for course in courses:
            if not include_concluded and course.get("workflow_state") not in {None, "available"}:
                continue
            entry = {
                k: course.get(k)
                for k in ("id", "name", "course_code", "workflow_state", "start_at", "end_at", "term")
            }
            enrollment = next(
                (
                    x
                    for x in course.get("enrollments", [])
                    if x.get("type") in {"student", "StudentEnrollment"}
                ),
                {},
            )
            entry.update(
                enrollment_type=enrollment.get("type", "student"),
                current_score=enrollment.get("computed_current_score"),
                current_grade=enrollment.get("computed_current_grade"),
                url=f"{CANVAS_ORIGIN}/courses/{course['id']}",
            )
            out.append(entry)
        return out

    async def get_course_details(self, course_id):
        prefix = context("course", course_id)
        course = await self.client.get(prefix, [("include[]", "syllabus_body"), ("include[]", "term")])
        warnings = []
        try:
            course["tabs"] = await self.client.all(prefix + "/tabs")
        except ReaderError as error:
            warnings.append(error.as_dict())
        return result(
            enrich(course, f"{CANVAS_ORIGIN}/courses/{course_id}"), complete=not warnings, warnings=warnings
        )

    async def get_modules(self, course_id, include_items=True):
        prefix = context("course", course_id)
        modules = await self.client.all(
            prefix + "/modules",
            [("include[]", "items"), ("include[]", "content_details")] if include_items else None,
        )
        for module in modules:
            if include_items:
                items = module.get("items")
                if items is None or len(items) != module.get("items_count", len(items)):
                    items = await self.client.all(
                        f"{prefix}/modules/{module['id']}/items", [("include[]", "content_details")]
                    )
                module["items"] = [self.module_item(x) for x in items]
            else:
                module.pop("items", None)
        return sanitize(modules)

    @staticmethod
    def module_item(item):
        return {
            **item,
            "url": public_url(item.get("html_url") or item.get("url") or ""),
            **({"external_url": public_url(item["external_url"])} if item.get("external_url") else {}),
        }

    async def read_module_item(self, course_id, module_item_id, module_id=None):
        prefix = context("course", course_id)
        positive(module_item_id)
        if module_id:
            item = await self.client.get(f"{prefix}/modules/{positive(module_id)}/items/{module_item_id}")
        else:
            modules = await self.get_modules(course_id)
            item = next((i for m in modules for i in m.get("items", []) if i["id"] == module_item_id), None)
            if item is None:
                raise ReaderError("unavailable", "Module item is unavailable to this account.")
        kind, identifier = item.get("type"), item.get("content_id")
        if kind == "Page" and item.get("page_url"):
            read = await self.get_page("course", course_id, item["page_url"])
        elif kind == "Assignment" and identifier:
            read = result(await self.get_assignment_details(course_id, identifier))
        elif kind == "Discussion" and identifier:
            read = await self.get_discussion("course", course_id, identifier)
        elif kind == "Quiz" and identifier:
            read = await self.get_quiz(course_id, identifier)
        elif kind == "File" and identifier:
            read = result(await self.get_file_metadata(identifier), next_tool="read_canvas_file")
        elif kind in {"ExternalUrl", "ExternalTool"}:
            read = {
                "status": "external",
                "complete": False,
                "message": "This item requires an external system; use its connector or open the source link.",
            }
        elif kind == "SubHeader":
            read = result({"title": item.get("title")})
        else:
            read = {
                "status": "unavailable",
                "complete": False,
                "message": "Canvas did not expose a readable content identifier.",
            }
        return {"module_item": sanitize(self.module_item(item)), "content": read}

    async def list_pages(self, context_type, context_id, limit=50, cursor=None):
        if context_type == "user":
            raise ReaderError("unsupported", "Canvas Pages use course or group contexts.")
        return await self.listing(context(context_type, context_id) + "/pages", limit=limit, cursor=cursor)

    async def get_page(self, context_type, context_id, page_url):
        prefix = context(context_type, context_id)
        page = await self.client.get(prefix + "/pages/" + page_slug(page_url))
        return result(
            enrich(page, f"{CANVAS_ORIGIN}/{context_type}s/{context_id}/pages/{page_slug(page_url)}")
        )

    @staticmethod
    def assignment(raw, course_id):
        keys = (
            "id",
            "name",
            "due_at",
            "unlock_at",
            "lock_at",
            "points_possible",
            "grading_type",
            "submission_types",
            "allowed_attempts",
            "published",
            "description",
        )
        item = {k: raw.get(k) for k in keys}
        item.update(
            course_id=course_id,
            url=public_url(
                raw.get("html_url") or f"{CANVAS_ORIGIN}/courses/{course_id}/assignments/{raw['id']}"
            ),
        )
        submission = raw.get("submission") or {}
        item["submission"] = {
            k: submission.get(k) for k in ("workflow_state", "submitted_at", "late", "missing")
        }
        for key in ("score", "grade", "attempt", "attachments", "body", "url"):
            if key in submission:
                item["submission"][key] = submission[key]
        for key in (
            "rubric",
            "rubric_settings",
            "attachments",
            "locked_for_user",
            "lock_info",
            "lock_explanation",
            "quiz_id",
            "discussion_topic",
        ):
            if key in raw:
                item[key] = raw[key]
        return sanitize(enrich(item, item["url"]))

    async def get_course_assignments(self, course_id, order_by="due_at"):
        if order_by not in {"position", "name", "due_at"}:
            raise ReaderError("invalid_input", "Unsupported assignment ordering.")
        data = await self.client.all(
            context("course", course_id) + "/assignments",
            [("include[]", "submission"), ("order_by", order_by)],
        )
        return [self.assignment(x, course_id) for x in data]

    async def get_assignment_details(self, course_id, assignment_id):
        raw = await self.client.get(
            f"{context('course', course_id)}/assignments/{positive(assignment_id)}",
            [("include[]", "submission")],
        )
        return self.assignment(raw, course_id)

    async def get_announcements(self, course_ids=None, start_date=None, end_date=None):
        ids = course_ids if course_ids is not None else [x["id"] for x in await self.list_courses()]
        if not ids:
            return []
        params = [("context_codes[]", f"course_{positive(x)}") for x in ids]
        params += [(k, v) for k, v in (("start_date", start_date), ("end_date", end_date)) if v]
        data = await self.client.all("/api/v1/announcements", params)
        return sanitize(
            [
                {
                    **{k: None for k in ("delayed_post_at", "last_reply_at", "author", "read_state")},
                    **enrich(x),
                    "course_id": self.course_id(x),
                    "url": public_url(x.get("html_url", "")),
                }
                for x in data
            ]
        )

    @staticmethod
    def course_id(item):
        code = item.get("context_code", "")
        return int(code[7:]) if code.startswith("course_") and code[7:].isdigit() else item.get("course_id")

    async def get_schedule(self, course_ids=None, start_date=None, end_date=None, type="assignment"):
        if type not in {"event", "assignment", "sub_assignment"}:
            raise ReaderError("invalid_input", "Unsupported calendar type.")
        ids = course_ids if course_ids is not None else [x["id"] for x in await self.list_courses()]
        if not ids:
            return []
        params = [("context_codes[]", f"course_{positive(x)}") for x in ids] + [("type", type)]
        params += [(k, v) for k, v in (("start_date", start_date), ("end_date", end_date)) if v]
        events = await self.client.all("/api/v1/calendar_events", params)
        for event in events:
            event["course_id"] = self.course_id(event)
            event["url"] = public_url(event.get("html_url") or event.get("url") or "")
            event.setdefault("description", None)
            assignment = event.get("assignment")
            if assignment:
                assignment["url"] = public_url(
                    assignment.get("html_url") or assignment.get("url") or event["url"]
                )
        return sanitize([enrich(x) for x in events])

    async def list_discussions(
        self, context_type, context_id, only_announcements=False, limit=50, cursor=None
    ):
        params = [("only_announcements", str(only_announcements).lower())]
        return await self.listing(
            context(context_type, context_id) + "/discussion_topics", params, limit=limit, cursor=cursor
        )

    async def get_discussion(self, context_type, context_id, topic_id):
        url = f"{context(context_type, context_id)}/discussion_topics/{positive(topic_id)}"
        topic = await self.client.get(url)
        return result(
            enrich(topic, f"{CANVAS_ORIGIN}/{context_type}s/{context_id}/discussion_topics/{topic_id}"),
            replies_visible=topic.get("user_can_see_posts", True),
        )

    async def list_discussion_entries(self, context_type, context_id, topic_id, limit=50, cursor=None):
        if not 1 <= limit <= 100:
            raise ReaderError("invalid_input", "limit must be between 1 and 100.")
        path = f"{context(context_type, context_id)}/discussion_topics/{positive(topic_id)}"
        topic = await self.client.get(path)
        if topic.get("user_can_see_posts") is False:
            code = "initial_post_required" if topic.get("require_initial_post") else "forbidden"
            raise ReaderError(code, "Canvas does not currently expose replies to this account.")
        scope = "discussion:" + path
        state = self.client.cursors.decode(cursor, scope)
        raw = await self.client.get(path + "/view", {"include_new_entries": "1"})
        entries = {}
        stack = [(x, None) for x in reversed(raw.get("view", []))]
        while stack:
            node, parent = stack.pop()
            entry = dict(node)
            children = entry.pop("replies", [])
            entry.setdefault("parent_id", parent)
            entries[str(entry["id"])] = entry
            stack.extend((x, entry["id"]) for x in reversed(children))
        stack = [(x, None) for x in reversed(raw.get("new_entries", []))]
        while stack:
            node, parent = stack.pop()
            key = str(node["id"])
            entries[key] = {**entries.get(key, {}), **node}
            entries[key].setdefault("parent_id", parent)
            children = entries[key].pop("replies", [])
            stack.extend((x, node["id"]) for x in reversed(children))
        # Stable ID order avoids repeated/omitted entries when posts arrive between calls.
        ordered = sorted(entries.values(), key=lambda x: int(x["id"]))
        remaining = [x for x in ordered if int(x["id"]) > state.get("after_id", 0)]
        page = remaining[:limit]
        participants = {str(x["id"]): x for x in raw.get("participants", [])}
        anonymous = topic.get("anonymous_state") in {"full_anonymity", "partial_anonymity"} or topic.get(
            "is_anonymous"
        )
        for item in page:
            if item.get("deleted"):
                item.pop("message", None)
            if not anonymous and not item.get("is_anonymous"):
                author = participants.get(str(item.get("user_id")))
                if author:
                    item["author"] = {k: author[k] for k in ("id", "display_name") if k in author}
            else:
                for key in ("user_id", "author", "user"):
                    item.pop(key, None)
            item.update(
                enrich(
                    item,
                    f"{CANVAS_ORIGIN}/{context_type}s/{context_id}/discussion_topics/{topic_id}#entry-{item['id']}",
                )
            )
        more = len(remaining) > len(page)
        return result(
            page,
            complete=not more,
            next_cursor=self.client.cursors.encode(scope, {"after_id": int(page[-1]["id"])})
            if more
            else None,
            total_visible=len(ordered),
            ordering="entry_id",
            consistency="live",
        )

    async def get_file_metadata(self, file_id):
        return self.file_metadata(await self.client.get(f"/api/v1/files/{positive(file_id)}"))

    @staticmethod
    def file_metadata(raw):
        fields = (
            "id",
            "folder_id",
            "display_name",
            "filename",
            "size",
            "created_at",
            "updated_at",
            "modified_at",
            "locked",
            "hidden",
            "mime_class",
            "url",
        )
        return sanitize(
            {
                **{k: raw.get(k) for k in fields},
                **raw,
                "content_type": raw.get("content-type") or raw.get("content_type"),
            }
        )

    async def list_course_files(self, course_id, search_term=None, content_types=None):
        params = [("content_types[]", x) for x in content_types or []]
        if search_term:
            params.append(("search_term", search_term))
        return [
            self.file_metadata(x)
            for x in await self.client.all(context("course", course_id) + "/files", params)
        ]

    async def list_files(
        self, context_type, context_id, folder_id=None, search_term=None, limit=50, cursor=None
    ):
        await self.check_personal_context(context_type, context_id)
        prefix = f"/api/v1/folders/{positive(folder_id)}" if folder_id else context(context_type, context_id)
        return await self.listing(
            prefix + "/files",
            {"search_term": search_term} if search_term else None,
            limit=limit,
            cursor=cursor,
        )

    async def list_folders(self, context_type, context_id, folder_id=None, limit=50, cursor=None):
        await self.check_personal_context(context_type, context_id)
        prefix = f"/api/v1/folders/{positive(folder_id)}" if folder_id else context(context_type, context_id)
        return await self.listing(prefix + "/folders", limit=limit, cursor=cursor)

    async def check_personal_context(self, kind, identifier):
        if kind == "user" and identifier != self.client.settings.canvas_user_id:
            raise ReaderError("forbidden", "Only the configured user's personal files may be read.")

    async def get_my_submission(self, course_id, assignment_id):
        path = f"{context('course', course_id)}/assignments/{positive(assignment_id)}/submissions/self"
        data = await self.client.get(
            path,
            [
                ("include[]", x)
                for x in (
                    "submission_history",
                    "submission_comments",
                    "submission_html_comments",
                    "rubric_assessment",
                    "full_rubric_assessment",
                    "read_status",
                )
            ],
        )
        for comment in data.get("submission_comments", []):
            if comment.get("comment"):
                comment["comment_content"] = normalize_html(comment["comment"])
        return result(
            enrich(
                data,
                f"{CANVAS_ORIGIN}/courses/{course_id}/assignments/{assignment_id}/submissions/{self.client.settings.canvas_user_id}",
            )
        )

    async def get_my_grades(self, course_id, limit=50, cursor=None):
        page = await self.client.page(
            context("course", course_id) + "/assignments",
            [("include[]", "submission")],
            limit=limit,
            cursor=cursor,
        )
        grades = [
            {
                "assignment_id": x["id"],
                "name": x.get("name"),
                "points_possible": x.get("points_possible"),
                "submission": x.get("submission"),
                "source_url": x.get("html_url"),
            }
            for x in page.pop("data")
        ]
        return result(grades, **page)

    async def list_quizzes(self, course_id, engine="classic", limit=50, cursor=None):
        prefix = self.quiz_prefix(course_id, engine)
        return await self.listing(prefix, limit=limit, cursor=cursor)

    @staticmethod
    def quiz_prefix(course_id, engine):
        positive(course_id)
        if engine not in {"classic", "new"}:
            raise ReaderError("invalid_input", "engine must be classic or new.")
        return f"/api/{'v1' if engine == 'classic' else 'quiz/v1'}/courses/{course_id}/quizzes"

    async def get_quiz(self, course_id, quiz_id, engine="classic", include_questions=False):
        path = self.quiz_prefix(course_id, engine) + f"/{positive(quiz_id)}"
        data = await self.client.get(path)
        warnings = []
        if include_questions:
            try:
                data["questions"] = await self.client.all(
                    path + ("/questions" if engine == "classic" else "/items")
                )
            except ReaderError as error:
                warnings.append({"part": "questions", **error.as_dict()})
        if engine == "classic":
            try:
                submissions = await self.client.all(path + "/submissions", list_key="quiz_submissions")
                data["my_submissions"] = [
                    x
                    for x in submissions
                    if str(x.get("user_id")) == str(self.client.settings.canvas_user_id)
                ]
            except ReaderError as error:
                warnings.append({"part": "my_submissions", **error.as_dict()})
        else:
            try:
                data["my_submission"] = (await self.get_my_submission(course_id, quiz_id))["data"]
            except ReaderError as error:
                warnings.append({"part": "my_submission", **error.as_dict()})
        source = f"{CANVAS_ORIGIN}/courses/{course_id}/{'quizzes' if engine == 'classic' else 'assignments'}/{quiz_id}"
        return result(
            enrich(data, source), source_url=source, engine=engine, complete=not warnings, warnings=warnings
        )

    async def list_my_groups(self, limit=50, cursor=None):
        return await self.listing("/api/v1/users/self/groups", limit=limit, cursor=cursor)

    async def get_planner(self, start_date=None, end_date=None, limit=50, cursor=None):
        params = {k: v for k, v in {"start_date": start_date, "end_date": end_date}.items() if v}
        return await self.listing("/api/v1/planner/items", params, limit=limit, cursor=cursor)

    async def get_todo(self, limit=50, cursor=None):
        return await self.listing("/api/v1/users/self/todo", limit=limit, cursor=cursor)

    async def list_conversations(self, scope=None, limit=50, cursor=None):
        if scope and scope not in {"unread", "starred", "archived", "sent"}:
            raise ReaderError("invalid_input", "Unsupported Inbox scope.")
        return await self.listing(
            "/api/v1/conversations", {"scope": scope} if scope else None, limit=limit, cursor=cursor
        )

    async def get_conversation(self, conversation_id):
        data = await self.client.get(
            f"/api/v1/conversations/{positive(conversation_id)}", {"auto_mark_as_read": "false"}
        )

        def messages(items):
            for message in items:
                message.update(enrich(message))
                messages(message.get("forwarded_messages", []))

        messages(data.get("messages", []))
        return result(data, source_url=f"{CANVAS_ORIGIN}/conversations/{conversation_id}")

    async def list_media(self, context_type, context_id, limit=50, cursor=None):
        return await self.listing(
            context(context_type, context_id) + "/media_objects",
            [("exclude[]", "sources")],
            limit=limit,
            cursor=cursor,
        )

    async def get_media(self, media_id, attachment=False):
        identifier = page_slug(media_id)
        family = "media_attachments" if attachment else "media_objects"
        tracks = await self.client.all(
            f"/api/v1/{family}/{identifier}/media_tracks",
            [("include[]", field) for field in ("content", "webvtt_content", "updated_at")],
        )
        return result(
            {"media_id": media_id, "tracks": tracks},
            source_url=f"{CANVAS_ORIGIN}/{family}/{identifier}",
            note="Existing captions and transcripts only; no transcription is generated.",
        )

    async def read_canvas_url(self, url):
        p = urlsplit(url)
        if p.scheme != "https" or p.netloc != urlsplit(CANVAS_ORIGIN).netloc or p.username or p.password:
            return {
                "status": "external",
                "complete": False,
                "source_url": public_url(url),
                "message": "Use the external system's connector or open its source link.",
            }
        pieces = [unquote(x) for x in p.path.strip("/").split("/")]
        if pieces[:2] == ["api", "v1"]:
            pieces = pieces[2:]
        try:
            if pieces[0] == "files" and len(pieces) >= 2:
                return result(await self.get_file_metadata(int(pieces[1])), next_tool="read_canvas_file")
            if pieces[0] == "conversations" and len(pieces) == 2:
                return await self.get_conversation(int(pieces[1]))
            if pieces[0] in {"courses", "groups"}:
                kind, identifier = pieces[0][:-1], int(pieces[1])
                if len(pieces) == 2 and kind == "course":
                    return await self.get_course_details(identifier)
                resource = pieces[2]
                if resource == "pages" and len(pieces) == 4:
                    return await self.get_page(kind, identifier, pieces[3])
                if resource in {"discussion_topics", "announcements"} and len(pieces) == 4:
                    return await self.get_discussion(kind, identifier, int(pieces[3]))
                if resource == "files" and len(pieces) >= 4:
                    return result(await self.get_file_metadata(int(pieces[3])), next_tool="read_canvas_file")
                if kind == "course" and resource == "assignments" and len(pieces) == 4:
                    return result(await self.get_assignment_details(identifier, int(pieces[3])))
                if kind == "course" and resource == "quizzes" and len(pieces) == 4:
                    return await self.get_quiz(identifier, int(pieces[3]))
                if kind == "course" and pieces[2:4] == ["modules", "items"] and len(pieces) == 5:
                    return await self.read_module_item(identifier, int(pieces[4]))
        except (ValueError, IndexError):
            pass
        raise ReaderError("unsupported", "This Canvas URL is not a supported content link.")

    async def search_canvas_content(
        self, context_type, context_id, query, content_types=None, include_body=False, limit=20, cursor=None
    ):
        kinds = content_types or ["pages", "discussions", "assignments", "files"]
        allowed = {"pages", "discussions", "announcements", "assignments", "files"}
        if not query.strip() or not set(kinds) <= allowed or not 1 <= limit <= 50:
            raise ReaderError(
                "invalid_input", "Provide a query, supported content types, and limit between 1 and 50."
            )
        if context_type != "course" and "assignments" in kinds:
            kinds = [x for x in kinds if x != "assignments"]
        scope = json.dumps(["search", context_type, context_id, query, kinds, include_body])
        state = self.client.cursors.decode(cursor, scope)
        type_index, upstream_cursor = state.get("type_index", 0), state.get("upstream_cursor")
        hits, searched, warnings = [], [], []
        scanned = 0
        while type_index < len(kinds) and scanned < 50 and len(hits) < limit:
            kind = kinds[type_index]
            path = (
                context(context_type, context_id)
                + "/"
                + ("discussion_topics" if kind in {"discussions", "announcements"} else kind)
            )
            params = (
                {"only_announcements": str(kind == "announcements").lower()}
                if kind in {"discussions", "announcements"}
                else None
            )
            try:
                batch = await self.client.page(path, params, limit=1, cursor=upstream_cursor)
            except ReaderError as error:
                warnings.append({"content_type": kind, **error.as_dict()})
                if error.retryable:
                    break
                type_index, upstream_cursor = type_index + 1, None
                continue
            for item in batch["data"]:
                scanned += 1
                title = item.get("title") or item.get("name") or item.get("display_name") or ""
                body = ""
                if include_body:
                    if kind == "pages":
                        try:
                            item = {
                                **item,
                                **(await self.get_page(context_type, context_id, item["url"]))["data"],
                            }
                        except ReaderError as error:
                            warnings.append(
                                {"content_type": kind, "id": item.get("page_id"), **error.as_dict()}
                            )
                    body = normalize_html(
                        item.get("body") or item.get("message") or item.get("description") or ""
                    )["text"]
                searched.append(
                    {
                        "content_type": kind,
                        "id": item.get("id", item.get("page_id")),
                        "fields": ["title"] + (["body"] if body else []),
                    }
                )
                haystack = title + "\n" + body
                if query.casefold() in haystack.casefold():
                    location = haystack.casefold().find(query.casefold())
                    hits.append(
                        {
                            "content_type": kind,
                            "id": item.get("id", item.get("page_id")),
                            "title": title,
                            "page_url": item.get("url") if kind == "pages" else None,
                            "source_url": public_url(
                                item.get("html_url")
                                or item.get("source_url")
                                or (
                                    f"{CANVAS_ORIGIN}/{context_type}s/{context_id}/pages/{page_slug(item['url'])}"
                                    if kind == "pages"
                                    else f"{CANVAS_ORIGIN}/{context_type}s/{context_id}/{('discussion_topics' if kind in {'discussions', 'announcements'} else kind)}/{item['id']}"
                                )
                            ),
                            "excerpt": haystack[max(0, location - 120) : location + 400],
                        }
                    )
            upstream_cursor = batch["next_cursor"]
            if not upstream_cursor:
                type_index += 1
        more = type_index < len(kinds)
        return result(
            hits,
            complete=not more and not warnings,
            next_cursor=self.client.cursors.encode(
                scope, {"type_index": type_index, "upstream_cursor": upstream_cursor}
            )
            if more
            else None,
            searched=searched,
            warnings=warnings,
            search_coverage="Titles and requested native bodies; attachment contents and discussion replies use their dedicated readers.",
        )

    async def academic_snapshot(self, announcement_days=7, schedule_days=14):
        for days in (announcement_days, schedule_days):
            if not 1 <= days <= 365:
                raise ReaderError("invalid_input", "Date windows must be between 1 and 365 days.")
        today = datetime.now(UTC)
        courses = await self.list_courses()
        ids = [c["id"] for c in courses]
        warnings = []

        async def optional(operation):
            try:
                return await operation
            except ReaderError as error:
                warnings.append(error.as_dict())
                return []

        announcements = await optional(
            self.get_announcements(
                ids, (today - timedelta(days=announcement_days)).isoformat(), today.isoformat()
            )
        )
        schedule = await optional(
            self.get_schedule(ids, today.isoformat(), (today + timedelta(days=schedule_days)).isoformat())
        )
        return {
            "generated_at": today.isoformat(),
            "courses": courses,
            "recent_announcements": announcements,
            "upcoming_assignments": schedule,
            "complete": not warnings,
            "warnings": warnings,
        }

    async def academic_brief(self, announcement_days=7, due_days=14, recent_file_days=7):
        if not 1 <= recent_file_days <= 365:
            raise ReaderError("invalid_input", "recent_file_days must be between 1 and 365.")
        data = await self.academic_snapshot(announcement_days, due_days)
        today = datetime.now(UTC)
        overdue, due_soon, recent_files = [], [], []
        for course in data["courses"]:
            try:
                assignments = await self.get_course_assignments(course["id"])
                for assignment in assignments:
                    sub = assignment["submission"]
                    date = assignment.get("due_at")
                    due = datetime.fromisoformat(date.replace("Z", "+00:00")) if date else None
                    if sub.get("missing") or (
                        due and due < today and sub.get("workflow_state") in {None, "unsubmitted"}
                    ):
                        overdue.append(assignment)
                    elif due and today <= due <= today + timedelta(days=due_days):
                        due_soon.append(assignment)
            except ReaderError as error:
                data["warnings"].append({"course_id": course["id"], **error.as_dict()})
            try:
                for file in await self.list_course_files(course["id"]):
                    updated = file.get("updated_at")
                    if updated and datetime.fromisoformat(
                        updated.replace("Z", "+00:00")
                    ) >= today - timedelta(days=recent_file_days):
                        recent_files.append(file)
            except ReaderError as error:
                data["warnings"].append({"course_id": course["id"], **error.as_dict()})
        return {
            **data,
            "due_soon": due_soon,
            "overdue_or_missing": overdue,
            "recent_files": recent_files,
            "complete": not data["warnings"],
        }

import asyncio
import json
import random
import re
from urllib.parse import parse_qsl, urljoin, urlsplit

import httpx

from .config import CANVAS_ORIGIN, Settings
from .cursors import Cursors
from .errors import ReaderError

# Deliberate endpoint allowlist. No generic Canvas API tool is exposed.
READ_PATHS = [
    r"/api/v1/users/self(?:/profile|/groups|/todo|/files|/folders)?",
    r"/api/v1/courses(?:/\d+(?:/tabs|/enrollments|/assignment_groups)?)?",
    r"/api/v1/(?:courses|groups)/\d+/pages(?:/[^/]+)?",
    r"/api/v1/courses/\d+/modules(?:/\d+/items(?:/\d+)?)?",
    r"/api/v1/(?:courses|groups)/\d+/discussion_topics(?:/\d+(?:/view|/entries(?:/\d+/replies)?|/entry_list)?)?",
    r"/api/v1/courses/\d+/assignments(?:/\d+(?:/submissions/self)?)?",
    r"/api/v1/(?:courses|groups|users)/\d+/(?:files|folders)",
    r"/api/v1/folders/\d+(?:/files|/folders)?",
    r"/api/v1/files/\d+",
    r"/api/v1/(?:announcements|calendar_events|planner/items|conversations(?:/\d+)?)",
    r"/api/v1/courses/\d+/quizzes(?:/\d+(?:/questions|/submissions)?)?",
    r"/api/quiz/v1/courses/\d+/quizzes(?:/\d+(?:/items)?)?",
    r"/api/v1/(?:media_objects|media_attachments)(?:/[^/]+/media_tracks)?",
    r"/api/v1/(?:courses|groups)/\d+/(?:media_objects|media_attachments)",
]


class CanvasClient:
    def __init__(self, settings: Settings, http: httpx.AsyncClient | None = None):
        self.settings = settings
        self.http = http or httpx.AsyncClient(
            timeout=settings.api_timeout_seconds, follow_redirects=False, trust_env=False
        )
        self.cursors = Cursors(settings.jwt_signing_key.get_secret_value())
        self._identity_verified = False
        self._identity_lock = asyncio.Lock()
        self._requests = asyncio.Semaphore(4)

    def validate_url(self, path: str) -> str:
        url = urljoin(CANVAS_ORIGIN, path)
        p = urlsplit(url)
        if (
            p.scheme != "https"
            or p.netloc != urlsplit(CANVAS_ORIGIN).netloc
            or p.fragment
            or p.username
            or p.password
            or not any(re.fullmatch(pattern, p.path) for pattern in READ_PATHS)
            or re.search(r"%(?:2e|2f|5c)|\\|\.\.", p.path, flags=re.I)
        ):
            raise ReaderError("unsupported", "This URL is outside the supported Canvas read endpoints.")
        if any(k in {"as_user_id", "access_token", "token", "student_id"} for k, _ in parse_qsl(p.query)):
            raise ReaderError("forbidden", "Impersonation and URL credentials are not permitted.")
        return url

    async def verify_identity(self):
        if self._identity_verified:
            return
        async with self._identity_lock:
            if self._identity_verified:
                return
            if not self.settings.canvas_access_token.get_secret_value() or not self.settings.canvas_user_id:
                raise ReaderError("not_configured", "Canvas credentials have not been configured.")
            data, _ = await self._request("/api/v1/users/self/profile")
            if str(data.get("id")) != str(self.settings.canvas_user_id):
                raise ReaderError("forbidden", "Canvas token does not belong to the configured account.")
            self._identity_verified = True

    async def get(self, path: str, params=None):
        await self.verify_identity()
        return (await self._request(path, params))[0]

    async def _request(self, path: str, params=None):
        url = self.validate_url(path)
        pairs = list(params.items()) if isinstance(params, dict) else list(params or [])
        if any(k in {"as_user_id", "access_token", "student_id", "token"} for k, _ in pairs):
            raise ReaderError("forbidden", "Unsupported request parameter.")
        # Canvas GET /conversations/:id otherwise changes unread status.
        if re.fullmatch(r"/api/v1/conversations/\d+", urlsplit(url).path):
            p = httpx.URL(url)
            url = str(p.copy_remove_param("auto_mark_as_read"))
            pairs = [(k, v) for k, v in pairs if k != "auto_mark_as_read"] + [("auto_mark_as_read", "false")]
        async with self._requests:
            for attempt in range(4):
                try:
                    async with self.http.stream(
                        "GET",
                        url,
                        params=pairs or None,
                        headers={
                            "Authorization": "Bearer " + self.settings.canvas_access_token.get_secret_value(),
                            "Accept": "application/json",
                            "User-Agent": "CanvasReader/0.1",
                        },
                    ) as response:
                        raw = bytearray()
                        async for chunk in response.aiter_bytes():
                            raw.extend(chunk)
                            if len(raw) > 16 * 1024 * 1024:
                                raise ReaderError(
                                    "too_large", "Canvas response exceeds the bounded read limit."
                                )
                        status = response.status_code
                        if status in {429, 500, 502, 503, 504} and attempt < 3:
                            try:
                                delay = float(response.headers.get("Retry-After", 2**attempt))
                            except ValueError:
                                delay = 2**attempt
                            await asyncio.sleep(min(max(delay, 0), 8) + random.random() * 0.1)
                            continue
                        if status == 401:
                            self._identity_verified = False
                            raise ReaderError("unauthorized", "Canvas authentication expired or was revoked.")
                        if status == 403:
                            if b"require_initial_post" in raw:
                                raise ReaderError(
                                    "initial_post_required",
                                    "Canvas requires your initial post before replies are visible.",
                                )
                            raise ReaderError(
                                "forbidden", "Canvas does not permit this account to read the content."
                            )
                        if status == 404:
                            raise ReaderError(
                                "unavailable", "Content was not found or is unavailable to this account."
                            )
                        if status == 423:
                            raise ReaderError("locked", "Canvas has locked this content.")
                        if status in {429, 500, 502, 503, 504}:
                            raise ReaderError(
                                "transient_error",
                                "Canvas is temporarily unavailable; retry this read.",
                                retryable=True,
                            )
                        if status >= 300:
                            raise ReaderError("unsupported", "Canvas rejected this read operation.")
                        try:
                            data = json.loads(raw)
                        except ValueError:
                            raise ReaderError(
                                "upstream_error", "Canvas returned an unexpected response format."
                            ) from None
                        next_url = response.links.get("next", {}).get("url")
                        if next_url:
                            next_url = self.validate_url(urljoin(str(response.url), next_url))
                            if urlsplit(next_url).path != urlsplit(url).path:
                                raise ReaderError("upstream_error", "Unexpected pagination destination.")
                        return data, next_url
                except (httpx.HTTPError, OSError):
                    if attempt == 3:
                        raise ReaderError(
                            "transient_error", "Canvas network request failed.", retryable=True
                        ) from None
                    await asyncio.sleep(0.2 * 2**attempt)

    async def page(self, path, params=None, *, limit=50, cursor=None, scope=None, list_key=None):
        await self.verify_identity()
        if not 1 <= limit <= 100:
            raise ReaderError("invalid_input", "limit must be between 1 and 100.")
        scope = scope or json.dumps([path, params, list_key], sort_keys=True)
        state = self.cursors.decode(cursor, scope)
        next_url, offset = state.get("url", path), state.get("offset", 0)
        output = []
        seen = set()
        for _ in range(20):
            if next_url in seen:
                raise ReaderError("upstream_error", "Canvas returned a pagination cycle.")
            seen.add(next_url)
            query = params if next_url == path and "url" not in state else None
            if query is not None:
                query = list(query.items()) if isinstance(query, dict) else list(query)
            if next_url == path and "url" not in state:
                query = (query or []) + [("per_page", 100)]
            try:
                raw, following = await self._request(next_url, query)
            except ReaderError as error:
                if not output:
                    raise
                return {
                    "data": output,
                    "complete": False,
                    "next_cursor": self.cursors.encode(scope, {"url": next_url, "offset": offset}),
                    "error": error.as_dict(),
                }
            items = raw.get(list_key, []) if list_key and isinstance(raw, dict) else raw
            if not isinstance(items, list):
                raise ReaderError("upstream_error", "Expected a Canvas list response.")
            take = min(limit - len(output), len(items) - offset)
            output.extend(items[offset : offset + take])
            offset += take
            if offset < len(items):
                # Preserve initial query in the resumed URL, never repeat a different request.
                resume = str(httpx.URL(next_url, params=query)) if query else next_url
                return {
                    "data": output,
                    "complete": False,
                    "next_cursor": self.cursors.encode(scope, {"url": resume, "offset": offset}),
                }
            next_url, offset = following, 0
            if not next_url:
                return {"data": output, "complete": True, "next_cursor": None}
            if len(output) == limit:
                break
        return {
            "data": output,
            "complete": False,
            "next_cursor": self.cursors.encode(scope, {"url": next_url, "offset": offset}),
        }

    async def all(self, path, params=None, *, list_key=None):
        out, cursor = [], None
        for _ in range(100):
            page = await self.page(path, params, limit=100, cursor=cursor, list_key=list_key)
            out.extend(page["data"])
            if page.get("error"):
                raise ReaderError("partial", "Canvas returned incomplete results; use the paginated reader.")
            cursor = page["next_cursor"]
            if not cursor:
                return out
        raise ReaderError(
            "too_large", "This list needs the paginated reader; no complete result is available."
        )

    async def close(self):
        await self.http.aclose()

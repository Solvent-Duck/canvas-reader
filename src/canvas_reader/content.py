import re
from datetime import UTC, datetime
from urllib.parse import urljoin, urlsplit, urlunsplit

from bs4 import BeautifulSoup
from markdownify import markdownify

from .config import CANVAS_ORIGIN


def now() -> str:
    return datetime.now(UTC).isoformat()


def public_url(url: str) -> str:
    """Strip bearer/signed query parameters from citations and embedded references."""
    parsed = urlsplit(urljoin(CANVAS_ORIGIN + "/", url))
    if parsed.scheme not in {"https", "http"} or not parsed.hostname:
        return ""
    if parsed.username or parsed.password:
        return ""
    return urlunsplit((parsed.scheme, parsed.netloc, parsed.path, "", parsed.fragment))


def normalize_html(html: str, base_url: str = CANVAS_ORIGIN) -> dict:
    soup = BeautifulSoup(html or "", "html.parser")
    for item in soup(["script", "style", "form", "input", "button", "object"]):
        item.decompose()
    links, images, attachments, media = [], [], [], []
    for node in soup.find_all(["a", "img", "iframe", "video", "audio", "source", "track"]):
        attr = "href" if node.name == "a" else "src"
        raw = node.get(attr, "")
        url = public_url(urljoin(base_url, raw)) if raw else ""
        ref = {"url": url, "text": node.get_text(" ", strip=True) or node.get("alt", "")}
        if url:
            node[attr] = url
            (links if node.name == "a" else images if node.name == "img" else media).append(ref)
            match = re.search(r"/files/(\d+)(?:/|$)", urlsplit(url).path)
            if match and urlsplit(url).hostname == urlsplit(CANVAS_ORIGIN).hostname:
                attachments.append({**ref, "file_id": int(match[1])})
        elif attr in node.attrs:
            del node[attr]
    text = markdownify(str(soup), heading_style="ATX", bullets="-").strip()
    return {"text": text, "links": links, "images": images, "attachments": attachments, "media": media}


def enrich(item: dict, source_url: str = "") -> dict:
    item = dict(item)
    source = public_url(item.get("html_url") or source_url) if (item.get("html_url") or source_url) else ""
    for field in ("body", "message", "description", "syllabus_body", "instructions"):
        if isinstance(item.get(field), str):
            item[field + "_content"] = normalize_html(item[field], source or CANVAS_ORIGIN)
    if source:
        item["source_url"] = source
    return item


def sanitize(value):
    if isinstance(value, dict):
        return {
            k: sanitize(v)
            for k, v in value.items()
            if k.lower() not in {"access_token", "token", "verifier", "avatar_url", "avatar_image_url"}
        }
    if isinstance(value, list):
        return [sanitize(v) for v in value]
    if isinstance(value, str):
        # URLs embedded in HTML/text must be scrubbed too.
        value = re.sub(
            r"((?:href|src|data-api-endpoint)\s*=\s*)([\"'])(.*?)\2",
            lambda m: m[1] + m[2] + public_url(m[3]) + m[2],
            value,
            flags=re.IGNORECASE,
        )
        return re.sub(r"https?://[^\s<>\"'\)]+", lambda m: public_url(m[0]), value)
    return value


def result(data, *, source_url: str = "", complete: bool = True, next_cursor=None, **extra):
    return {
        "data": sanitize(data),
        "source_url": public_url(source_url) if source_url else "",
        "retrieved_at": now(),
        "complete": complete,
        "next_cursor": next_cursor,
        "status": "ok" if complete else "partial",
        **extra,
    }

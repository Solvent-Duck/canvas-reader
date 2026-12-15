import asyncio
import base64
import hashlib
import ipaddress
import json
import os
import shutil
import signal
import socket
import sys
import tempfile
import time
from contextlib import suppress
from pathlib import Path
from urllib.parse import urljoin, urlsplit

import httpx

from .client import CanvasClient
from .config import CANVAS_ORIGIN
from .content import result
from .errors import ReaderError
from .network import download_transport
from .service import Reader, positive


def allowed_download_host(host: str) -> bool:
    return host == urlsplit(CANVAS_ORIGIN).hostname or any(
        host.endswith("." + suffix)
        for suffix in ("instructure.com", "canvas-user-content.com", "inscloudgate.net", "amazonaws.com")
    )


async def validate_download_url(url: str):
    p = urlsplit(url)
    if (
        p.scheme != "https"
        or p.username
        or p.password
        or p.port not in {None, 443}
        or not p.hostname
        or not allowed_download_host(p.hostname)
    ):
        raise ReaderError("forbidden", "Canvas returned an unsupported download destination.")
    try:
        addresses = await asyncio.get_running_loop().getaddrinfo(p.hostname, 443, type=socket.SOCK_STREAM)
    except OSError:
        raise ReaderError("transient_error", "Download host could not be resolved.", retryable=True) from None
    if not addresses or any(not ipaddress.ip_address(a[4][0]).is_global for a in addresses):
        raise ReaderError("forbidden", "Private network downloads are not permitted.")


class Documents:
    def __init__(self, client: CanvasClient, download_http=None):
        self.client = client
        self.settings = client.settings
        self.download_http = download_http or httpx.AsyncClient(
            timeout=20, follow_redirects=False, trust_env=False, transport=download_transport()
        )
        self._lock = asyncio.Lock()
        self._worker_slots = asyncio.Semaphore(1)
        self._cache: dict[str, tuple[float, Path, int]] = {}
        self._cleanup_task = None
        self.settings.cache_path.mkdir(parents=True, exist_ok=True, mode=0o700)

    def start_cleanup(self):
        async def sweep():
            while True:
                await asyncio.sleep(30)
                async with self._lock:
                    self._evict()
                    for path in self.settings.cache_path.glob("file-*"):
                        if time.time() - path.stat().st_mtime > self.settings.cache_ttl_seconds:
                            path.unlink(missing_ok=True)

        self._cleanup_task = asyncio.create_task(sweep())

    async def close(self):
        if self._cleanup_task:
            self._cleanup_task.cancel()
            with suppress(asyncio.CancelledError):
                await self._cleanup_task
        await self.download_http.aclose()
        for _, path, _ in self._cache.values():
            path.unlink(missing_ok=True)

    async def _download(self, metadata: dict, max_bytes: int) -> Path:
        url = metadata.get("url")
        if not url:
            raise ReaderError("unavailable", "Canvas did not provide a download URL.")
        if metadata.get("size", 0) > max_bytes:
            raise ReaderError("too_large", "File exceeds the configured download ceiling.")
        # Fresh URL from authenticated metadata only. No user-supplied download URLs.
        fd, filename = tempfile.mkstemp(prefix="file-", dir=self.settings.cache_path)
        os.close(fd)
        path = Path(filename)
        try:
            for _ in range(6):
                await validate_download_url(url)
                headers = {}
                if urlsplit(url).netloc == urlsplit(CANVAS_ORIGIN).netloc:
                    headers["Authorization"] = (
                        "Bearer " + self.settings.canvas_access_token.get_secret_value()
                    )
                async with self.download_http.stream("GET", url, headers=headers) as response:
                    if response.status_code in {301, 302, 303, 307, 308}:
                        location = response.headers.get("location")
                        if not location:
                            raise ReaderError("unavailable", "Canvas download redirect is incomplete.")
                        url = urljoin(url, location)
                        continue
                    if response.status_code in {401, 403}:
                        raise ReaderError(
                            "expired_download", "Canvas download authorization expired.", retryable=True
                        )
                    if response.status_code != 200:
                        raise ReaderError("transient_error", "Canvas file download failed.", retryable=True)
                    try:
                        length = int(response.headers.get("content-length", "0"))
                    except ValueError:
                        length = 0
                    if length > max_bytes:
                        raise ReaderError("too_large", "File exceeds the configured download ceiling.")
                    count = 0
                    with path.open("wb") as stream:
                        async for chunk in response.aiter_bytes():
                            count += len(chunk)
                            if count > max_bytes:
                                raise ReaderError(
                                    "too_large", "File exceeds the configured download ceiling."
                                )
                            stream.write(chunk)
                    return path
            raise ReaderError("forbidden", "Download exceeded the redirect limit.")
        except BaseException:
            path.unlink(missing_ok=True)
            raise

    def _evict(self, required=0):
        now = time.monotonic()
        for key, (expires, path, _) in list(self._cache.items()):
            if expires <= now:
                path.unlink(missing_ok=True)
                del self._cache[key]
        while (
            self._cache and sum(v[2] for v in self._cache.values()) + required > self.settings.cache_max_bytes
        ):
            key = min(self._cache, key=lambda k: self._cache[k][0])
            self._cache.pop(key)[1].unlink(missing_ok=True)

    async def source(self, file_id, max_bytes=None):
        positive(file_id)
        ceiling = min(
            max_bytes if max_bytes is not None else self.settings.download_max_bytes,
            self.settings.download_max_bytes,
            self.settings.cache_max_bytes,
        )
        if ceiling < 1:
            raise ReaderError("invalid_input", "max_bytes must be positive.")
        # Every cache hit and expired-URL retry must revalidate file access.
        metadata = await self.client.get(f"/api/v1/files/{file_id}")
        if metadata.get("locked_for_user"):
            raise ReaderError("locked", "Canvas has not made this file readable.")
        revision = metadata.get("modified_at") or metadata.get("updated_at")
        key = hashlib.sha256(
            json.dumps([self.settings.canvas_user_id, file_id, revision, metadata.get("size")]).encode()
        ).hexdigest()
        async with self._lock:
            self._evict()
            if key in self._cache:
                path = self._cache[key][1]
                if path.stat().st_size > ceiling:
                    raise ReaderError("too_large", "File exceeds max_bytes.")
                return metadata, path, key
            for attempt in range(2):
                try:
                    path = await self._download(metadata, ceiling)
                    break
                except ReaderError as error:
                    if error.code != "expired_download" or attempt:
                        raise
                    metadata = await self.client.get(f"/api/v1/files/{file_id}")
                    if metadata.get("locked_for_user"):
                        raise ReaderError("locked", "Canvas has not made this file readable.") from None
                    revision = metadata.get("modified_at") or metadata.get("updated_at")
                    key = hashlib.sha256(
                        json.dumps(
                            [self.settings.canvas_user_id, file_id, revision, metadata.get("size")]
                        ).encode()
                    ).hexdigest()
            size = path.stat().st_size
            self._evict(size)
            self._cache[key] = (time.monotonic() + self.settings.cache_ttl_seconds, path, size)
            return metadata, path, key

    async def _process(self, path, metadata, options):
        cache_key = (
            "extract:"
            + hashlib.sha256(
                json.dumps(
                    [
                        self.settings.canvas_user_id,
                        metadata.get("id"),
                        metadata.get("modified_at") or metadata.get("updated_at"),
                        metadata.get("size"),
                        options,
                    ],
                    sort_keys=True,
                ).encode()
            ).hexdigest()
        )
        with tempfile.TemporaryDirectory(prefix="canvas-extract-") as temporary:
            work = Path(temporary)
            # Copy before awaiting a worker slot, so concurrent cache eviction cannot remove our source.
            shutil.copyfile(path, work / "input")
            async with self._worker_slots:
                async with self._lock:
                    self._evict()
                    if cache_key in self._cache:
                        return json.loads(self._cache[cache_key][1].read_bytes())
                request = {
                    "input": str(work / "input"),
                    "filename": metadata.get("filename") or metadata.get("display_name", ""),
                    "mime": metadata.get("content-type", ""),
                    "work": str(work),
                    **options,
                }
                environment = {
                    "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
                    "LANG": "C.UTF-8",
                    "HOME": str(work),
                    "TMPDIR": str(work),
                    "OMP_THREAD_LIMIT": "1",
                    "PYTHONPATH": str(Path(__file__).parents[1]),
                }
                proc = await asyncio.create_subprocess_exec(
                    sys.executable,
                    "-m",
                    "canvas_reader.document_worker",
                    stdin=asyncio.subprocess.PIPE,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.DEVNULL,
                    env=environment,
                    cwd=work,
                    start_new_session=True,
                )
                try:
                    stdout, _ = await asyncio.wait_for(
                        proc.communicate(json.dumps(request).encode()),
                        self.settings.processing_timeout_seconds,
                    )
                except BaseException:
                    try:
                        os.killpg(proc.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                    await proc.wait()
                    raise
                if proc.returncode:
                    raise ReaderError(
                        "extraction_failed", "Document processing failed or exceeded resource limits."
                    )
                try:
                    data = json.loads(stdout)
                except ValueError:
                    raise ReaderError(
                        "extraction_failed", "Document processor returned an invalid response."
                    ) from None
                if "error" in data:
                    raise ReaderError(data["error"], data["message"])
                if len(stdout) <= self.settings.cache_max_bytes:
                    async with self._lock:
                        self._evict(len(stdout))
                        fd, filename = tempfile.mkstemp(
                            prefix="file-extracted-", dir=self.settings.cache_path
                        )
                        with os.fdopen(fd, "wb") as cached:
                            cached.write(stdout)
                        self._cache[cache_key] = (
                            time.monotonic() + self.settings.cache_ttl_seconds,
                            Path(filename),
                            len(stdout),
                        )
                return data

    async def read(
        self,
        file_id,
        max_bytes=None,
        max_chars=20000,
        start_page=1,
        page_count=5,
        cursor=None,
        force_ocr=False,
    ):
        if not 1 <= max_chars <= 100000 or not 1 <= page_count <= 20 or start_page < 1:
            raise ReaderError(
                "invalid_input", "Use max_chars 1–100000, page_count 1–20, and start_page >= 1."
            )
        metadata, path, revision = await self.source(file_id, max_bytes)
        scope = f"file:{file_id}:{revision}:{force_ocr}"
        state = self.client.cursors.decode(cursor, scope)
        data = await self._process(
            path,
            metadata,
            {
                "operation": "read",
                "start_page": state.get("page", start_page),
                "page_count": page_count,
                "offset": state.get("offset", 0),
                "max_chars": max_chars,
                "force_ocr": force_ocr,
            },
        )
        next_state = data.pop("next", None)
        citation = f"{CANVAS_ORIGIN}/files/{file_id}"
        for page in data["pages"]:
            page["source_url"] = citation + f"#page={page['page']}"
        text = "\n\n".join(x["text"] for x in data["pages"])
        return {
            "file": Reader.file_metadata(metadata),
            "readable": True,
            "extracted_chars": len(text),
            "total_chars": data.pop("processed_chars"),
            "total_chars_complete": data.pop("all_units_counted"),
            "total_chars_scope": "Full text of the units processed in this call; exact document total only when total_chars_complete is true.",
            "file_id": file_id,
            "filename": metadata.get("display_name") or metadata.get("filename"),
            "content_type": metadata.get("content-type"),
            "text": text,
            "truncated": bool(next_state),
            **result(
                data,
                source_url=citation,
                complete=not next_state,
                next_cursor=self.client.cursors.encode(scope, next_state) if next_state else None,
            ),
        }

    async def render(self, file_id, page=1):
        if page < 1:
            raise ReaderError("invalid_input", "page must be positive.")
        metadata, path, _ = await self.source(file_id)
        data = await self._process(path, metadata, {"operation": "render", "start_page": page})
        raw = base64.b64decode(data.pop("image"))
        return raw, result(data, source_url=f"{CANVAS_ORIGIN}/files/{file_id}#page={page}")

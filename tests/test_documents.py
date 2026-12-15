import asyncio
import io
import socket
import subprocess
import sys

import httpx
import pytest
from PIL import Image, ImageDraw, ImageFont
from reportlab.lib.utils import ImageReader
from reportlab.pdfgen.canvas import Canvas

from canvas_reader.documents import Documents, validate_download_url
from canvas_reader.errors import ReaderError

BASE = "https://canvas.example.edu"


def pdf_bytes(pages=2, scanned=False, rotate=False):
    stream = io.BytesIO()
    pdf = Canvas(stream)
    for number in range(pages):
        if scanned and (scanned != "mixed" or number % 2):
            image = Image.new("RGB", (1200, 1500), "white")
            draw = ImageDraw.Draw(image)
            font = ImageFont.truetype("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf", 38)
            for line in range(14):
                draw.text(
                    (60, 90 + line * 70),
                    f"Canvas reader sample page {number + 1} line {line + 1}",
                    font=font,
                    fill="black",
                )
            if rotate:
                image = image.rotate(90, expand=True)
            pdf.drawImage(ImageReader(image), 0, 0, width=595, height=800)
        else:
            pdf.drawString(
                50,
                750,
                f"Canvas reader native page {number + 1} with enough selectable text to avoid unnecessary OCR.",
            )
            pdf.drawString(50, 700, "Continuation must preserve every character without omissions.")
        pdf.showPage()
    pdf.save()
    return stream.getvalue()


async def document_fixture(
    client, respx_mock, monkeypatch, raw, filename="sample.pdf", mime="application/pdf"
):
    async def valid(url):
        return None

    monkeypatch.setattr("canvas_reader.documents.validate_download_url", valid)
    respx_mock.get(BASE + "/api/v1/files/7").mock(
        return_value=httpx.Response(
            200,
            json={
                "id": 7,
                "filename": filename,
                "display_name": filename,
                "content-type": mime,
                "size": len(raw),
                "updated_at": "2026-09-14T00:00:00Z",
                "url": BASE + "/files/7/download?verifier=SECRET",
            },
        )
    )
    route = respx_mock.get(BASE + "/files/7/download").mock(return_value=httpx.Response(200, content=raw))
    return Documents(client), route


async def test_native_pdf_page_and_character_continuation(client, respx_mock, monkeypatch):
    documents, download = await document_fixture(client, respx_mock, monkeypatch, pdf_bytes())
    full = await documents.read(7)
    assert full["readable"] and full["file"]["content_type"] == "application/pdf"
    assert full["extracted_chars"] == full["total_chars"] == len(full["text"])
    assert full["total_chars_complete"]
    cursor, chunks = None, []
    for _ in range(30):
        value = await documents.read(7, max_chars=31, page_count=1, cursor=cursor)
        chunks.extend((p["page"], p["text"]) for p in value["data"]["pages"])
        cursor = value["next_cursor"]
        if cursor is None:
            break
    for page in full["data"]["pages"]:
        assert "".join(text for number, text in chunks if number == page["page"]) == page["text"]
    assert download.call_count == 1
    assert value["complete"]
    image, metadata = await documents.render(7, page=2)
    assert image.startswith(b"\x89PNG") and metadata["data"]["page"] == 2
    await documents.close()


@pytest.mark.parametrize("rotate", [False, True])
async def test_scanned_pdf_ocr(client, respx_mock, monkeypatch, rotate):
    documents, _ = await document_fixture(
        client, respx_mock, monkeypatch, pdf_bytes(1, scanned=True, rotate=rotate)
    )
    value = await documents.read(7)
    assert "canvas" in value["text"].lower()
    assert value["data"]["pages"][0]["method"] == "ocr"
    await documents.close()


async def test_mixed_pdf_ocr_only_on_scanned_pages(client, respx_mock, monkeypatch):
    documents, _ = await document_fixture(client, respx_mock, monkeypatch, pdf_bytes(2, scanned="mixed"))
    value = await documents.read(7)
    assert [p["method"] for p in value["data"]["pages"]] == ["native", "ocr"]
    assert value["complete"]
    await documents.close()


async def test_extraction_cache_rechecks_access_and_revision(client, respx_mock, monkeypatch):
    import json
    from pathlib import Path
    from unittest.mock import AsyncMock

    from test_additional import assert_contract_fields

    documents, download = await document_fixture(
        client, respx_mock, monkeypatch, b"text", "file.txt", "text/plain"
    )
    spawn = AsyncMock(wraps=asyncio.create_subprocess_exec)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    first = await documents.read(7)
    second = await documents.read(7)
    assert first["text"] == second["text"] and spawn.call_count == 1
    shape = json.loads((Path(__file__).parent / "fixtures/legacy_extensions.json").read_text())[
        "read_canvas_file"
    ]
    assert_contract_fields(shape, first)
    assert first["extracted_chars"] == first["total_chars"] == 4
    assert sum(v[2] for v in documents._cache.values()) <= client.settings.cache_max_bytes
    route = respx_mock.get(BASE + "/api/v1/files/7")
    assert route.call_count == 2
    route.mock(
        return_value=httpx.Response(
            200,
            json={
                "id": 7,
                "filename": "file.txt",
                "size": 4,
                "updated_at": "changed",
                "url": BASE + "/files/7/download",
            },
        )
    )
    await documents.read(7)
    assert spawn.call_count == download.call_count == 2
    documents._cache = {key: (0, path, size) for key, (_, path, size) in documents._cache.items()}
    documents._evict()
    assert not documents._cache and not list(client.settings.cache_path.iterdir())
    await documents.close()


async def test_lock_on_download_refresh_is_respected(client, respx_mock, monkeypatch):
    documents, _ = await document_fixture(client, respx_mock, monkeypatch, b"text", "file.txt", "text/plain")
    respx_mock.get(BASE + "/api/v1/files/7").mock(
        side_effect=[
            httpx.Response(200, json={"id": 7, "filename": "file.txt", "url": BASE + "/files/7/download"}),
            httpx.Response(200, json={"id": 7, "locked_for_user": True}),
        ]
    )
    respx_mock.get(BASE + "/files/7/download").mock(return_value=httpx.Response(403))
    with pytest.raises(ReaderError) as error:
        await documents.read(7)
    assert error.value.code == "locked" and not documents._cache
    await documents.close()


async def test_document_deadline_kills_worker_group(client, respx_mock, monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, Mock

    documents, _ = await document_fixture(client, respx_mock, monkeypatch, b"text", "file.txt", "text/plain")
    client.settings.processing_timeout_seconds = 1

    async def blocked(*args):
        await asyncio.Future()

    process = SimpleNamespace(pid=12345678, communicate=blocked, wait=AsyncMock())
    monkeypatch.setattr(asyncio, "create_subprocess_exec", AsyncMock(return_value=process))
    kill = Mock()
    monkeypatch.setattr("canvas_reader.documents.os.killpg", kill)
    with pytest.raises(TimeoutError):
        await documents.read(7)
    kill.assert_called_once()
    process.wait.assert_awaited_once()
    await documents.close()


async def test_revoked_permission_blocks_cached_content(client, respx_mock, monkeypatch):
    documents, _ = await document_fixture(client, respx_mock, monkeypatch, b"hello", "file.txt", "text/plain")
    await documents.read(7)
    respx_mock.get(BASE + "/api/v1/files/7").mock(return_value=httpx.Response(403))
    with pytest.raises(ReaderError) as error:
        await documents.read(7)
    assert error.value.code == "forbidden"
    await documents.close()


async def test_oversized_stream_is_removed(client, respx_mock, monkeypatch):
    documents, _ = await document_fixture(
        client, respx_mock, monkeypatch, b"x" * 100, "file.txt", "text/plain"
    )
    with pytest.raises(ReaderError) as error:
        await documents.read(7, max_bytes=50)
    assert error.value.code == "too_large"
    assert not list(client.settings.cache_path.iterdir())
    await documents.close()


async def test_cross_origin_download_strips_canvas_authorization(client, respx_mock, monkeypatch):
    documents, _ = await document_fixture(client, respx_mock, monkeypatch, b"text", "file.txt", "text/plain")
    respx_mock.get(BASE + "/files/7/download").mock(
        return_value=httpx.Response(
            302, headers={"Location": "https://bucket.s3.amazonaws.com/object?signature=secret"}
        )
    )

    def signed(request):
        assert "authorization" not in request.headers
        return httpx.Response(200, content=b"text")

    respx_mock.get("https://bucket.s3.amazonaws.com/object").mock(side_effect=signed)
    assert (await documents.read(7))["text"] == "text"
    await documents.close()


async def test_canvas_storage_redirect_chain(client, respx_mock, monkeypatch):
    documents, _ = await document_fixture(client, respx_mock, monkeypatch, b"text", "file.txt", "text/plain")
    # Exercise the actual allowlist and DNS checks for the production Canvas redirect chain.
    monkeypatch.setattr("canvas_reader.documents.validate_download_url", validate_download_url)

    async def public(*args, **kwargs):
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443))]

    monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", public)
    intermediary = "https://a8808-7.cluster54.canvas-user-content.com/download"
    storage = "https://inst-fs-iad-prod.inscloudgate.net/files/document?signature=secret"

    def canvas(request):
        assert "authorization" in request.headers
        return httpx.Response(302, headers={"Location": intermediary})

    def redirect(request):
        assert "authorization" not in request.headers
        return httpx.Response(302, headers={"Location": storage})

    def download(request):
        assert "authorization" not in request.headers
        return httpx.Response(200, content=b"text")

    respx_mock.get(BASE + "/files/7/download").mock(side_effect=canvas)
    respx_mock.get(intermediary).mock(side_effect=redirect)
    respx_mock.get(storage).mock(side_effect=download)
    _, path, _ = await documents.source(7)
    assert path.read_bytes() == b"text"
    await documents.close()


async def test_expired_download_refreshes_metadata(client, respx_mock, monkeypatch):
    documents, _ = await document_fixture(client, respx_mock, monkeypatch, b"text", "file.txt", "text/plain")
    route = respx_mock.get(BASE + "/files/7/download").mock(
        side_effect=[httpx.Response(403), httpx.Response(200, content=b"text")]
    )
    assert (await documents.read(7))["text"] == "text"
    assert route.call_count == 2
    await documents.close()


@pytest.mark.parametrize(
    "url",
    [
        "https://127.0.0.1/file",
        "http://canvas.example.edu/file",
        "https://evil.test/file",
        "https://canvas.example.edu:444/file",
        "https://name:secret@canvas.example.edu/file",
        "https://inscloudgate.net.evil.test/file",
        "https://evilinscloudgate.net/file",
    ],
)
async def test_unsafe_download_destinations_rejected(url):
    with pytest.raises(ReaderError):
        await validate_download_url(url)


async def test_private_dns_destination_rejected(monkeypatch):
    loop = asyncio.get_running_loop()

    async def private(*args, **kwargs):
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("10.0.0.1", 443))]

    monkeypatch.setattr(loop, "getaddrinfo", private)
    with pytest.raises(ReaderError):
        await validate_download_url("https://canvas.example.edu/file")


@pytest.mark.parametrize("kind", ["corrupt", "encrypted"])
async def test_bad_pdf_errors_are_explicit(client, respx_mock, monkeypatch, kind):
    raw = b"%PDF-1.7\ncorrupted" if kind == "corrupt" else None
    if kind == "encrypted":
        from reportlab.lib.pdfencrypt import StandardEncryption

        stream = io.BytesIO()
        pdf = Canvas(stream, encrypt=StandardEncryption("password"))
        pdf.drawString(10, 10, "Hidden")
        pdf.save()
        raw = stream.getvalue()
    documents, _ = await document_fixture(client, respx_mock, monkeypatch, raw)
    with pytest.raises(ReaderError) as error:
        await documents.read(7)
    assert error.value.code in {"corrupt_document", "encrypted"}
    await documents.close()


@pytest.mark.parametrize("extension", ["docx", "pptx", "xlsx"])
async def test_office_text_and_render(client, respx_mock, monkeypatch, extension):
    stream = io.BytesIO()
    if extension == "docx":
        from docx import Document

        document = Document()
        document.add_heading("Office sample", 1)
        document.add_paragraph("Readable document body")
        document.save(stream)
    elif extension == "pptx":
        from pptx import Presentation

        document = Presentation()
        slide = document.slides.add_slide(document.slide_layouts[0])
        slide.shapes.title.text = "Office sample"
        document.save(stream)
    else:
        from openpyxl import Workbook

        document = Workbook()
        document.active["A1"] = "Office sample"
        document.save(stream)
    documents, _ = await document_fixture(
        client, respx_mock, monkeypatch, stream.getvalue(), "file." + extension, "application/octet-stream"
    )
    data = await documents.read(7)
    assert "Office sample" in data["text"]
    if extension == "xlsx":
        assert "Sheet!A1" in data["text"]
    image, _ = await documents.render(7)
    assert image.startswith(b"\x89PNG")
    await documents.close()


def test_worker_blocks_network_including_child_processes():
    script = """from canvas_reader.document_worker import restrict
import socket, subprocess, sys
restrict()
try:
    socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    raise AssertionError("network enabled")
except PermissionError:
    pass
r = subprocess.run([sys.executable, "-c", "import socket; socket.socket(socket.AF_INET6, socket.SOCK_STREAM)"], capture_output=True)
assert r.returncode != 0 and b"PermissionError" in r.stderr
print("blocked")
"""
    result = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "blocked"

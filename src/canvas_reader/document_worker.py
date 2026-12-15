"""Subprocess entry point. No service secrets; resource limits and inherited network denial."""

import base64
import errno
import json
import os
import resource
import socket
import subprocess
import sys
from pathlib import Path


def restrict():
    resource.setrlimit(resource.RLIMIT_CPU, (55, 55))
    resource.setrlimit(resource.RLIMIT_FSIZE, (100 * 1024 * 1024, 100 * 1024 * 1024))
    resource.setrlimit(resource.RLIMIT_NOFILE, (128, 128))
    if sys.platform != "linux":
        raise RuntimeError("Document processing requires the Linux Docker image for network isolation.")
    resource.setrlimit(resource.RLIMIT_AS, (2 * 1024**3, 2 * 1024**3))
    import pyseccomp as seccomp

    rule = seccomp.SyscallFilter(defaction=seccomp.ALLOW)
    for syscall in ("socket", "socketpair"):
        rule.add_rule(seccomp.ERRNO(errno.EPERM), syscall, seccomp.Arg(0, seccomp.NE, socket.AF_UNIX))
    for syscall in ("ptrace", "process_vm_readv", "process_vm_writev"):
        rule.add_rule(seccomp.ERRNO(errno.EPERM), syscall)
    rule.load()
    os.umask(0o077)


def run(argv):
    return subprocess.run(argv, check=True, capture_output=True, timeout=45).stdout


def render_pdf(path, page, work):
    target = work / f"page-{page}"
    run(
        [
            "pdftoppm",
            "-f",
            str(page),
            "-l",
            str(page),
            "-singlefile",
            "-scale-to",
            "2200",
            "-png",
            str(path),
            str(target),
        ]
    )
    return target.with_suffix(".png")


def ocr(path, work):
    from PIL import Image

    # Orientation detection is best effort: small pages may not have enough characters.
    oriented = path
    try:
        import re

        info = run(["tesseract", str(path), "stdout", "--psm", "0"]).decode()
        angle = int(re.search(r"Rotate: (\d+)", info)[1])
        if angle:
            oriented = work / "oriented.png"
            with Image.open(path) as image:
                image.rotate(-angle, expand=True).save(oriented)
    except (subprocess.SubprocessError, TypeError, ValueError):
        pass
    return run(["tesseract", str(oriented), "stdout", "-l", "eng", "--psm", "3"]).decode().strip()


def office_pdf(path, suffix, work):
    original = work / ("document" + suffix)
    original.write_bytes(path.read_bytes())
    profile_path = work / "lo-profile"
    (profile_path / "user").mkdir(parents=True)
    (profile_path / "user" / "registrymodifications.xcu").write_text(
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<oor:items xmlns:oor="http://openoffice.org/2001/registry">'
        '<item oor:path="/org.openoffice.Office.Common/Security/Scripting">'
        '<prop oor:name="MacroSecurityLevel" oor:op="fuse"><value>3</value></prop>'
        "</item></oor:items>"
    )
    profile = profile_path.as_uri()
    run(
        [
            "libreoffice",
            "-env:UserInstallation=" + profile,
            "--headless",
            "--convert-to",
            "pdf",
            "--outdir",
            str(work),
            str(original),
        ]
    )
    target = work / "document.pdf"
    if not target.exists():
        raise ValueError("Office conversion did not produce a PDF.")
    return target


def office_text(path, suffix):
    # Reject oversized ZIP expansions before libraries read Office parts.
    from zipfile import ZipFile

    with ZipFile(path) as archive:
        if (
            sum(x.file_size for x in archive.infolist()) > 100 * 1024 * 1024
            or len(archive.infolist()) > 20000
        ):
            raise ValueError("Office archive exceeds expansion limits.")
    if suffix == ".docx":
        from docx import Document

        doc = Document(path)
        blocks = []
        for block in doc.iter_inner_content():
            if hasattr(block, "text"):
                blocks.append(block.text)
            elif hasattr(block, "rows"):
                blocks.append("\n".join(" | ".join(c.text for c in row.cells) for row in block.rows))
        return [{"label": "Document", "text": "\n\n".join(blocks)}]
    if suffix == ".pptx":
        from pptx import Presentation

        presentation = Presentation(path)
        pages = []
        for number, slide in enumerate(presentation.slides, 1):
            blocks = []
            for shape in slide.shapes:
                if shape.has_text_frame:
                    blocks.append(shape.text)
                if shape.has_table:
                    blocks.append(
                        "\n".join(" | ".join(c.text for c in row.cells) for row in shape.table.rows)
                    )
            if slide.has_notes_slide:
                blocks.append("Speaker notes:\n" + slide.notes_slide.notes_text_frame.text)
            pages.append({"label": f"Slide {number}", "text": "\n\n".join(blocks)})
        return pages
    import io

    from openpyxl import load_workbook

    book = load_workbook(io.BytesIO(path.read_bytes()), read_only=True, data_only=False, keep_links=False)
    pages = []
    for sheet in book:
        blocks = []
        for row in sheet.iter_rows():
            for cell in row:
                if cell.value is not None:
                    blocks.append(f"{sheet.title}!{cell.coordinate}: {cell.value}")
        pages.append({"label": sheet.title, "text": "\n".join(blocks)})
    book.close()
    return pages


def extract(request):
    from PIL import Image, ImageOps

    Image.MAX_IMAGE_PIXELS = 30_000_000
    work, path = Path(request["work"]), Path(request["input"])
    suffix = Path(request["filename"]).suffix.lower()
    mime = request.get("mime", "")
    first = request["start_page"]
    render = request["operation"] == "render"
    with path.open("rb") as stream:
        header = stream.read(8)
    pdf = header.startswith(b"%PDF-")
    image_file = mime.startswith("image/") or suffix in {
        ".png",
        ".jpg",
        ".jpeg",
        ".webp",
        ".gif",
        ".tif",
        ".tiff",
        ".bmp",
    }
    office = suffix in {".docx", ".pptx", ".xlsx"}
    if office and render:
        path = office_pdf(path, suffix, work)
        pdf = True
    document = None
    pages = None
    if pdf:
        import pdfplumber

        document = pdfplumber.open(path)
        total = len(document.pages)
    elif image_file:
        with Image.open(path) as image:
            total = getattr(image, "n_frames", 1)
    elif office:
        pages = office_text(path, suffix)
        total = len(pages)
    elif (
        suffix
        in {
            ".txt",
            ".md",
            ".csv",
            ".tsv",
            ".json",
            ".html",
            ".htm",
            ".xml",
            ".yaml",
            ".yml",
            ".py",
            ".js",
            ".ts",
            ".tsx",
            ".jsx",
            ".c",
            ".cpp",
            ".h",
            ".java",
            ".r",
            ".rmd",
            ".sql",
            ".css",
            ".sh",
            ".log",
            ".vtt",
            ".srt",
        }
        or mime.startswith("text/")
        or mime in {"application/json", "application/xml"}
    ):
        text = path.read_text(encoding="utf-8-sig", errors="replace")
        if suffix in {".html", ".htm"}:
            from .content import normalize_html

            text = normalize_html(text)["text"]
        pages, total = [{"text": text, "label": "Text"}], 1
    else:
        return {"error": "unsupported", "message": "This format has no installed text or visual reader."}
    if first > total:
        return {"error": "invalid_input", "message": "Requested page is outside the document."}
    if render:
        if pdf:
            rendered = render_pdf(path, first, work)
        elif image_file:
            rendered = work / "image.png"
            with Image.open(path) as image:
                image.seek(first - 1)
                image = ImageOps.exif_transpose(image).convert("RGB")
                image.thumbnail((2200, 2200))
                image.save(rendered)
        else:
            return {
                "error": "unsupported",
                "message": "Visual rendering is available for PDF, Office documents, and images.",
            }
        return {
            "image": base64.b64encode(rendered.read_bytes()).decode(),
            "page": first,
            "total_pages": total,
            "mime_type": "image/png",
        }
    out, remaining = [], request["max_chars"]
    processed_chars = 0
    next_state = None
    last = min(total, first + request["page_count"] - 1)
    for number in range(first, last + 1):
        method = "native"
        tables = []
        label = f"Page {number}"
        if pdf:
            page = document.pages[number - 1]
            text = page.extract_text(layout=False) or ""
            tables = page.extract_tables()
            if request.get("force_ocr") or len("".join(text.split())) < 40:
                text = ocr(render_pdf(path, number, work), work)
                method = "ocr"
        elif image_file:
            rendered = work / "ocr-input.png"
            with Image.open(path) as image:
                image.seek(number - 1)
                ImageOps.exif_transpose(image).convert("RGB").save(rendered)
            text, method = ocr(rendered, work), "ocr"
        else:
            text, label = pages[number - 1]["text"], pages[number - 1]["label"]
        processed_chars += len(text) + (2 if out else 0)
        offset = request.get("offset", 0) if number == first else 0
        if out:
            remaining -= 2  # Account for the separators in the legacy combined text field.
        available = text[offset:]
        take = available[:remaining]
        truncated = len(take) < len(available)
        out.append(
            {
                "page": number,
                "label": label,
                "text": take,
                "method": method,
                "char_offset": offset,
                "page_complete": not truncated,
                "tables": tables if not truncated else [],
                "warnings": ["No text detected; inspect the page image."] if not text else [],
            }
        )
        remaining -= len(take)
        if truncated:
            next_state = {"page": number, "offset": offset + len(take)}
            break
        if remaining <= 2 and number < total:
            next_state = {"page": number + 1, "offset": 0}
            break
    if next_state is None and last < total:
        next_state = {"page": last + 1, "offset": 0}
    if document:
        document.close()
    return {
        "pages": out,
        "processed_chars": processed_chars,
        "all_units_counted": first == 1 and bool(out) and out[-1]["page"] == total,
        "total_pages": total,
        "next": next_state,
        "page_basis": "sheet"
        if suffix == ".xlsx"
        else "slide"
        if suffix == ".pptx"
        else "document"
        if suffix == ".docx" and not pdf
        else "page",
    }


def main():
    try:
        request = json.load(sys.stdin)
        restrict()
        response = extract(request)
    except Exception as error:
        names = []
        current = error
        while current is not None and len(names) < 10:
            names.append(type(current).__name__)
            current = current.__cause__ or current.__context__
        name = " ".join(names)
        code = (
            "encrypted"
            if "Password" in name
            else "corrupt_document"
            if any(x in name for x in ("PDFSyntaxError", "BadZipFile", "UnidentifiedImageError"))
            else "extraction_failed"
        )
        response = {
            "error": code,
            "message": "Document could not be processed; it may be encrypted, corrupt, or exceed resource limits.",
        }
    print(json.dumps(response))


if __name__ == "__main__":
    main()

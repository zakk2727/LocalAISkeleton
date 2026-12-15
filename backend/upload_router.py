import base64
import os
import sys
import time
from pathlib import Path
from typing import Any, Dict

from fastapi import APIRouter, File, HTTPException, UploadFile

_TOOLS_DIR = os.getenv("TOOLS_DIR", "/ai-platform/tools")
if _TOOLS_DIR not in sys.path:
    sys.path.insert(0, _TOOLS_DIR)

from prompt_guard import sanitize_untrusted_text, strip_hidden_html  # noqa: E402

router = APIRouter(prefix="/files", tags=["files"])

UPLOAD_DIR = Path(os.getenv("UPLOAD_DIR", "/ai-platform/workspace/uploads"))
UPLOAD_DIR.mkdir(parents=True, exist_ok=True)

IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".webp", ".gif"}
TEXT_EXTS = {".txt", ".md", ".csv", ".json", ".py", ".cs", ".yaml", ".yml", ".log", ".sql", ".xml", ".html"}


def _extract_pdf_text(file_path: Path) -> str:
    try:
        from pypdf import PdfReader
        reader = PdfReader(str(file_path))
        pages = [page.extract_text() or "" for page in reader.pages[:25]]
        return "\n".join(pages).strip()
    except Exception:
        return ""


def _extract_clean_html_text(raw_html: str) -> str:
    try:
        from bs4 import BeautifulSoup
        soup = BeautifulSoup(raw_html, "html.parser")
        strip_hidden_html(soup)
        for tag in soup(["script", "style", "noscript"]):
            tag.decompose()
        return soup.get_text("\n", strip=True)
    except Exception:
        return raw_html


@router.post("/upload")
async def upload_file(file: UploadFile = File(...)) -> Dict[str, Any]:
    if not file.filename:
        raise HTTPException(status_code=400, detail="Filename is required.")

    orig_name = Path(file.filename).name
    safe_name = f"{int(time.time())}_{orig_name}"
    dest_path = UPLOAD_DIR / safe_name
    raw_bytes = await file.read()

    if not raw_bytes:
        raise HTTPException(status_code=400, detail="Uploaded file is empty.")

    dest_path.write_bytes(raw_bytes)
    ext = dest_path.suffix.lower()
    mime_type = file.content_type or "application/octet-stream"

    result: Dict[str, Any] = {
        "filename": orig_name,
        "saved_path": str(dest_path),
        "mime_type": mime_type,
        "size_bytes": len(raw_bytes),
        "kind": "binary",
        "extracted_text": "",
        "image_data_url": "",
    }

    raw_extracted = ""
    if ext in IMAGE_EXTS or mime_type.startswith("image/"):
        b64 = base64.b64encode(raw_bytes).decode("ascii")
        clean_ext = ext.lstrip(".").replace("jpg", "jpeg") or "png"
        img_mime = mime_type if mime_type.startswith("image/") else f"image/{clean_ext}"
        result["kind"] = "image"
        result["mime_type"] = img_mime
        result["image_data_url"] = f"data:{img_mime};base64,{b64}"
    elif ext == ".pdf":
        result["kind"] = "document"
        raw_extracted = _extract_pdf_text(dest_path)[:24000]
    elif ext in TEXT_EXTS or mime_type.startswith("text/"):
        result["kind"] = "document"
        decoded = raw_bytes.decode("utf-8", errors="replace")
        if ext in (".html", ".htm") or mime_type == "text/html":
            decoded = _extract_clean_html_text(decoded)
        raw_extracted = decoded[:24000]

    if raw_extracted:
        guarded_text, guard_warnings = sanitize_untrusted_text(
            raw_extracted,
            source=f"attachment:{orig_name}",
            wrap=True,
        )
        result["extracted_text"] = guarded_text
        if guard_warnings:
            result["security_warnings"] = guard_warnings

    return result

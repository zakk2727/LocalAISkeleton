import base64
import os
import time
from pathlib import Path
from typing import Any, Dict
from fastapi import APIRouter, File, HTTPException, UploadFile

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


@router.post("/upload")
async def upload_file(file: UploadFile = File(...)) -> Dict[str, Any]:
    if not file.filename:
        raise HTTPException(status_code=400, detail="Filename is required.")

    safe_name = f"{int(time.time())}_{Path(file.filename).name}"
    dest_path = UPLOAD_DIR / safe_name
    raw_bytes = await file.read()

    if not raw_bytes:
        raise HTTPException(status_code=400, detail="Uploaded file is empty.")

    dest_path.write_bytes(raw_bytes)
    ext = dest_path.suffix.lower()
    mime_type = file.content_type or "application/octet-stream"

    result: Dict[str, Any] = {
        "filename": Path(file.filename).name,
        "saved_path": str(dest_path),
        "mime_type": mime_type,
        "size_bytes": len(raw_bytes),
        "kind": "binary",
        "extracted_text": "",
        "image_data_url": "",
    }
    
    if ext in IMAGE_EXTS or mime_type.startswith("image/"):
        b64 = base64.b64encode(raw_bytes).decode("ascii")
        clean_ext = ext.lstrip(".").replace("jpg", "jpeg") or "png"
        img_mime = mime_type if mime_type.startswith("image/") else f"image/{clean_ext}"
        result["kind"] = "image"
        result["mime_type"] = img_mime
        result["image_data_url"] = f"data:{img_mime};base64,{b64}"
    elif ext == ".pdf":
        result["kind"] = "document"
        result["extracted_text"] = _extract_pdf_text(dest_path)[:24000]
    elif ext in TEXT_EXTS or mime_type.startswith("text/"):
        result["kind"] = "document"
        result["extracted_text"] = raw_bytes.decode("utf-8", errors="replace")[:24000]

    return result

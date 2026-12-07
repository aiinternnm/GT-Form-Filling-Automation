"""Image metadata extraction with optional Tesseract OCR."""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from config.settings import Settings, get_settings
from processing.logging_setup import get_logger
from processing.models import EmailMessage, ExtractedDocument
from processing.utils import file_sha256, normalize_whitespace, truncate

logger = get_logger()


def parse_image(path: Path, settings: Settings | None = None) -> ExtractedDocument:
    settings = settings or get_settings()
    source_id = file_sha256(path)
    stat = path.stat()
    document = ExtractedDocument(
        path=path,
        file_type="image",
        text="",
        source_id=source_id,
        metadata={
            "source_id": source_id,
            "sha256": source_id,
            "filename": path.name,
            "size": stat.st_size,
            "modified_at": datetime.fromtimestamp(stat.st_mtime, tz=timezone.utc).isoformat(),
        },
        images=[
            {
                "filename": path.name,
                "content_type": _content_type(path),
                "size": stat.st_size,
                "saved_path": str(path),
            }
        ],
    )

    image = None
    try:
        from PIL import Image

        image = Image.open(path)
        document.metadata["width"], document.metadata["height"] = image.size
        document.metadata["mode"] = image.mode
    except Exception as exc:
        document.errors.append(f"Unable to read image metadata: {exc}")
        return document

    if settings.ocr_enabled:
        text = _ocr(path, image, settings)
        if text:
            document.text = normalize_whitespace(text)
            document.metadata["ocr_performed"] = True
        else:
            document.metadata["ocr_performed"] = False
    else:
        document.metadata["ocr_performed"] = False
        document.metadata["ocr_note"] = "OCR disabled; enable with GT_OCR_ENABLED=1"

    if document.text:
        document.messages.append(
            EmailMessage(
                index=1,
                sender="",
                recipients=[],
                cc=[],
                timestamp=datetime.fromtimestamp(stat.st_mtime, tz=timezone.utc),
                subject=path.stem,
                body=document.text,
                tables=[],
                source_reference=f"{path.name}#ocr",
                metadata={"document_type": "image_ocr", "excerpt": truncate(document.text)},
            )
        )
    return document


def _ocr(path: Path, image: Any, settings: Settings) -> str:
    try:
        import pytesseract  # type: ignore[import-not-found]
    except ImportError:
        logger.info("OCR requested but pytesseract is not installed")
        return ""
    try:
        processed = _preprocess(image)
        return pytesseract.image_to_string(processed, lang=settings.ocr_language)
    except Exception as exc:
        logger.warning("OCR failed for %s: %s", path, exc)
        return ""


def _preprocess(image: Any) -> Any:
    try:
        import cv2  # type: ignore[import-not-found]
        import numpy as np  # type: ignore[import-not-found]

        array = np.array(image.convert("L"))
        _, threshold = cv2.threshold(array, 0, 255, cv2.THRESH_BINARY + cv2.THRESH_OTSU)
        from PIL import Image

        return Image.fromarray(threshold)
    except ImportError:
        return image


def _content_type(path: Path) -> str:
    mapping = {
        ".png": "image/png",
        ".jpg": "image/jpeg",
        ".jpeg": "image/jpeg",
        ".tif": "image/tiff",
        ".tiff": "image/tiff",
        ".bmp": "image/bmp",
        ".webp": "image/webp",
    }
    return mapping.get(path.suffix.lower(), "application/octet-stream")

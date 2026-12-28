"""Page-image OCR for scanned documents.

A text layer is preferred. When a page has no usable text, the page is
rendered and read by the bitmap decoder, Tesseract, or the host OCR engine.
The result names the method so a fact can keep its source location.
"""

from __future__ import annotations

import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

_VISION_SWIFT = r'''
import Foundation
import Vision
import AppKit

let path = CommandLine.arguments[1]
guard let image = NSImage(contentsOfFile: path),
      let tiff = image.tiffRepresentation,
      let rep = NSBitmapImageRep(data: tiff),
      let cg = rep.cgImage else {
    exit(2)
}
let request = VNRecognizeTextRequest()
request.recognitionLevel = .accurate
request.usesLanguageCorrection = false
let handler = VNImageRequestHandler(cgImage: cg, options: [:])
try handler.perform([request])
let lines = (request.results ?? []).compactMap { $0.topCandidates(1).first?.string }
print(lines.joined(separator: "\n"))
'''

_VISION_BIN: Path | None = None
_VISION_FAILED = False


def ocr_image_bytes(data: bytes) -> tuple[str, str]:
    """Return ``(text, method)``. Method is empty when nothing could be read."""
    if not data:
        return "", ""
    from agetic_cdd_api.services_document_graph import ocr_image

    text = " ".join((ocr_image(data) or "").split())
    if text:
        method = "OCR" if shutil.which("tesseract") else "PAGE_IMAGE"
        return text, method
    vision = _vision_ocr(data)
    if vision:
        return vision, "OCR"
    return "", ""


def render_pdf_page(page: object, *, dpi: int = 140) -> bytes:
    """PNG bytes for one PDF page."""
    pix = page.get_pixmap(dpi=dpi)  # type: ignore[attr-defined]
    return pix.tobytes("png")


def _vision_ocr(data: bytes) -> str:
    binary = _vision_binary()
    if binary is None:
        return ""
    with tempfile.TemporaryDirectory() as folder:
        image_path = Path(folder) / "page.png"
        image_path.write_bytes(data)
        try:
            completed = subprocess.run(
                [str(binary), str(image_path)],
                check=False,
                capture_output=True,
                text=True,
                timeout=40,
            )
        except (OSError, subprocess.TimeoutExpired):
            return ""
    if completed.returncode != 0:
        return ""
    return " ".join((completed.stdout or "").split())


def _vision_binary() -> Path | None:
    global _VISION_BIN, _VISION_FAILED
    if _VISION_BIN is not None:
        return _VISION_BIN
    if _VISION_FAILED or sys.platform != "darwin" or not shutil.which("swiftc"):
        _VISION_FAILED = True
        return None
    cache = Path(tempfile.gettempdir()) / "agetic_vision_ocr"
    source = cache.with_suffix(".swift")
    try:
        stale = (not cache.exists()) or (not source.exists()) or cache.stat().st_mtime < source.stat().st_mtime
        if stale:
            source.write_text(_VISION_SWIFT, encoding="utf-8")
            compiled = subprocess.run(
                ["swiftc", "-O", str(source), "-o", str(cache)],
                check=False,
                capture_output=True,
                text=True,
                timeout=120,
            )
            if compiled.returncode != 0 or not cache.exists():
                _VISION_FAILED = True
                return None
        _VISION_BIN = cache
        return cache
    except (OSError, subprocess.TimeoutExpired):
        _VISION_FAILED = True
        return None

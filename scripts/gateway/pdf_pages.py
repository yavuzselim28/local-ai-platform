"""PDF → pages: text from the text layer, otherwise the page as PNG (for text recognition by the vision model).

Does NOT run in the gateway process (which uses the standard library only) but in the mlx-vlm venv, which has
pypdfium2 and Pillow:  ~/.local/pipx/venvs/mlx-vlm/bin/python pdf_pages.py < file.pdf
Output (stdout): JSON list [{"page": 1, "text": "…"} | {"page": 2, "image": "<base64-PNG>"}, …]
"""
from __future__ import annotations

import base64
import io
import json
import sys

import pypdfium2 as pdfium

MIN_TEXT_CHARS = 40          # fewer characters in the text layer → page counts as a scan
MIN_GOOD_RATIO = 0.85        # share of real characters (letters, digits, punctuation) — otherwise the layer is broken
RENDER_DPI = 150             # A4 ≈ 1240×1750 (2.2 MP). Measured 2026-12-04: same accuracy as 200 dpi,
                             # but half the time to "look" (6 instead of 13 s per dense contract page)
MAX_PIXELS = 4 * 1024 * 1024


def usable_text(text: str) -> bool:
    """Is the text layer real text? PDFs with fonts lacking a Unicode mapping (e.g. from PDF24/Ghostscript)
    yield control characters instead of letters (\x01\x04…) — on screen the page looks clean.
    Found 2026-12-05 in a funding notice: 5 pages of garbage were taken as text."""
    chars = [c for c in text if not c.isspace()]
    if len(chars) < MIN_TEXT_CHARS:
        return False
    good = sum(1 for c in chars if c.isprintable() and c != "\ufffd")
    letters = sum(1 for c in chars if c.isalpha())
    return good / len(chars) >= MIN_GOOD_RATIO and letters / len(chars) >= 0.4


def pages(data: bytes, max_pages: int) -> list[dict]:
    pdf = pdfium.PdfDocument(data)
    out = []
    for i in range(min(len(pdf), max_pages)):
        page = pdf[i]
        text = page.get_textpage().get_text_range().strip()
        if usable_text(text):
            out.append({"page": i + 1, "text": text})
            continue
        w, h = page.get_size()                       # in Punkt (1/72 Zoll)
        scale = RENDER_DPI / 72
        if w * h * scale * scale > MAX_PIXELS:
            scale = (MAX_PIXELS / (w * h)) ** 0.5
        img = page.render(scale=scale).to_pil().convert("RGB")
        buf = io.BytesIO()
        img.save(buf, "PNG", optimize=True)
        out.append({"page": i + 1, "image": base64.b64encode(buf.getvalue()).decode()})
    return out


if __name__ == "__main__":
    limit = int(sys.argv[1]) if len(sys.argv) > 1 else 50
    json.dump(pages(sys.stdin.buffer.read(), limit), sys.stdout)

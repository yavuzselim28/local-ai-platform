"""Text recognition for Open WebUI: scanned PDFs and images → Markdown, read by the local vision model.

Open WebUI reads PDFs without OCR (scan → empty text). It can, however, talk to a "PaddleOCR-vl" engine, and only
for PDFs and images — Word, Excel & co. stay with the built-in loaders. The gateway emulates that interface:

  POST /layout-parsing  {"file": <base64>, "fileType": 0 (PDF) | 1 (image)}
  → {"result": {"layoutParsingResults": [{"markdown": {"text": "…"}}, …]}}   (one page per entry)

PDF pages with a usable text layer are taken as is (fast, exact); scans are rendered as images
(pdf_pages.py in the mlx-vlm venv) and transcribed by the vision model — handwriting included.
Dependencies (PDF splitting, transcription) are injected → testable without models.
"""
from __future__ import annotations

import base64
import http.client
import json
import os
import subprocess
from concurrent.futures import ThreadPoolExecutor
from typing import Callable

from i18n import tr

from .config import MODEL_HOST, VISION

VLM_PYTHON = os.path.expanduser("~/.local/pipx/venvs/mlx-vlm/bin/python")
PDF_HELPER = os.path.join(os.path.dirname(os.path.abspath(__file__)), "pdf_pages.py")
MAX_PAGES = 50
PAGE_TIMEOUT_S = 600
# Transcribe pages concurrently: writing (token by token) is limited by memory bandwidth, not
# compute — mlx-vlm batches parallel requests. Measured 2026-12-04, dense contract page:
# 1 page 37 s, 4 in parallel 16 s per page, same accuracy.
PARALLEL_PAGES = 4
PROMPT = ("Transkribiere den gesamten Text auf diesem Bild exakt und vollständig als Markdown — gedruckt und "
          "handschriftlich, in der Originalsprache. Überschriften, Listen und Tabellen als Markdown, Unterschriften "
          "und Stempel als [Unterschrift] bzw. [Stempel: Text], Datumsangaben genau übernehmen. Nichts zusammenfassen, "
          "nichts ergänzen, nichts erfinden; Unleserliches als [unleserlich]. Gib nur die Transkription aus.")


def mime_of(data: bytes) -> str:
    for magic, mime in ((b"\x89PNG", "image/png"), (b"\xff\xd8", "image/jpeg"), (b"RIFF", "image/webp"),
                        (b"BM", "image/bmp"), (b"II*\x00", "image/tiff"), (b"MM\x00*", "image/tiff")):
        if data.startswith(magic):
            return mime
    return "image/png"


def strip_fence(text: str) -> str:
    """The model sometimes wraps the transcription in a ```markdown block — that is not part of the document."""
    t = text.strip()
    if t.startswith("```"):
        t = t.split("\n", 1)[1] if "\n" in t else ""
        if t.rstrip().endswith("```"):
            t = t.rstrip()[:-3]
    return t.strip()


def pdf_pages(data: bytes) -> list[dict]:
    """[{"page", "text"} | {"page", "image"}] via the helper in the mlx-vlm venv (pypdfium2)."""
    p = subprocess.run([VLM_PYTHON, PDF_HELPER, str(MAX_PAGES)], input=data, capture_output=True, timeout=300)
    if p.returncode != 0:
        raise RuntimeError(tr("PDF not readable: {stderr}", stderr=p.stderr.decode(errors='replace')[-300:]))
    return json.loads(p.stdout)


def transcribe(image_b64: str, mime: str) -> str:
    """Eine Seite vom Bild-Modell (mlx_vlm.server, :8084) abschreiben lassen."""
    body = {"model": VISION.hf_id, "max_tokens": 8192, "temperature": 0.0, "stream": False,
            "messages": [{"role": "user", "content": [
                {"type": "text", "text": PROMPT},
                {"type": "image_url", "image_url": {"url": f"data:{mime};base64,{image_b64}"}}]}]}
    conn = http.client.HTTPConnection(MODEL_HOST, VISION.port, timeout=PAGE_TIMEOUT_S)
    try:
        conn.request("POST", "/v1/chat/completions", body=json.dumps(body), headers={"Content-Type": "application/json"})
        resp = conn.getresponse()
        raw = resp.read()
        if resp.status != 200:
            raise RuntimeError(tr("Image model: HTTP {status} {raw!r}", status=resp.status, raw=raw[:200]))
        text = json.loads(raw)["choices"][0]["message"].get("content") or ""
        return strip_fence(text.split("</think>")[-1])
    finally:
        conn.close()


def layout_parsing(payload: dict, ensure_vision: Callable[[], bool],
                   split_pdf: Callable[[bytes], list[dict]] = pdf_pages,
                   read_image: Callable[[str, str], str] = transcribe) -> tuple[dict, dict]:
    """Antwort im PaddleOCR-vl-Format plus Statistik {"pages", "ocr_pages"}."""
    data = base64.b64decode(payload.get("file") or "")
    if not data:
        raise ValueError(tr("empty file"))
    if payload.get("fileType") == 1:
        pages = [{"page": 1, "image": base64.b64encode(data).decode(), "mime": mime_of(data)}]
    else:
        pages = split_pdf(data)
    scans = [p for p in pages if "text" not in p]
    if scans and not ensure_vision():
        raise RuntimeError(tr("The image model does not start — log: ~/Library/Logs/mlxvlm-vision.log"))
    with ThreadPoolExecutor(max_workers=PARALLEL_PAGES) as pool:   # map() keeps the page order
        read = list(pool.map(lambda p: read_image(p["image"], p.get("mime", "image/png")), scans))
    texts = iter(read)
    results = [{"markdown": {"text": p["text"] if "text" in p else next(texts)}} for p in pages]
    return ({"errorCode": 0, "result": {"layoutParsingResults": results}},
            {"pages": len(pages), "ocr_pages": len(scans)})

"""PDF → Seiten: Text aus der Textschicht, sonst die Seite als PNG (für die Texterkennung durch das Bild-Modell).

Läuft NICHT im Router-Prozess (der nutzt nur die Standardbibliothek), sondern im mlx-vlm-venv, das pypdfium2 und
Pillow hat:  ~/.local/pipx/venvs/mlx-vlm/bin/python pdf_pages.py < datei.pdf
Ausgabe (stdout): JSON-Liste [{"page": 1, "text": "…"} | {"page": 2, "image": "<base64-PNG>"}, …]
"""
from __future__ import annotations

import base64
import io
import json
import sys

import pypdfium2 as pdfium

MIN_TEXT_CHARS = 40          # weniger Zeichen in der Textschicht → Seite gilt als Scan
MIN_GOOD_RATIO = 0.85        # Anteil echter Zeichen (Buchstaben, Ziffern, Satzzeichen) — sonst ist die Schicht kaputt
RENDER_DPI = 150             # A4 ≈ 1240×1750 (2,2 MP). Gemessen 04.12.2026: gleiche Genauigkeit wie 200 dpi,
                             # aber halb so lange zum "Ansehen" (6 statt 13 s pro dichter Vertragsseite)
MAX_PIXELS = 4 * 1024 * 1024


def usable_text(text: str) -> bool:
    """Ist die Textschicht echter Text? PDFs mit Schriften ohne Unicode-Zuordnung (z.B. aus PDF24/Ghostscript)
    liefern beim Auslesen Steuerzeichen statt Buchstaben (\x01\x04…) — am Bildschirm sieht die Seite sauber aus.
    Gefunden 05.12.2026 an einer "Vereinspauschale": 5 Seiten Zeichensalat wurden als Text übernommen."""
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

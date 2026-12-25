"""Gateway tests: text recognition for Open WebUI (/layout-parsing)."""
import os
import subprocess
import time
import unittest

import gateway_fakes  # noqa: F401  (first: language)


# ── Text recognition for Open WebUI (/layout-parsing) ──────────
class TestPdfText(unittest.TestCase):
    """Broken text layers (fonts without a Unicode mapping) must count as scans — runs in the mlx-vlm venv."""
    def test_broken_text_layer_is_not_text(self):
        from gateway.ocr import VLM_PYTHON
        if not os.path.exists(VLM_PYTHON):
            self.skipTest("mlx-vlm-venv fehlt")
        code = ("import sys; sys.path.insert(0, 'gateway'); from pdf_pages import usable_text as u; "
                "print(u('Mietvertrag zwischen Herrn Max Mustermann und Frau Erika Beispiel, Miete 850 Euro.'), "
                "u(''.join(chr(i % 30 + 1) for i in range(300))), u('kurz'))")
        out = subprocess.run([VLM_PYTHON, "-c", code], capture_output=True, text=True, check=True, timeout=60,
                             cwd=os.path.dirname(os.path.abspath(__file__))).stdout.split()
        self.assertEqual(out, ["True", "False", "False"])

    def test_markdown_fence_is_removed(self):
        from gateway.ocr import strip_fence
        self.assertEqual(strip_fence("```markdown\n# Titel\nText\n```"), "# Titel\nText")
        self.assertEqual(strip_fence("# Titel ohne Block"), "# Titel ohne Block")


class TestOCR(unittest.TestCase):
    def run_ocr(self, payload, pages=None, vision_ok=True):
        import base64
        from gateway.ocr import layout_parsing
        self.calls = []
        def read(img, mime):
            self.calls.append(mime)
            return f"OCR {base64.b64decode(img)[:4]!r}"
        return layout_parsing(payload, ensure_vision=lambda: vision_ok,
                              split_pdf=lambda data: pages, read_image=read)

    def test_text_pages_skip_the_model(self):
        import base64
        pages = [{"page": 1, "text": "Mietvertrag"}, {"page": 2, "image": base64.b64encode(b"\x89PNGx").decode()}]
        answer, info = self.run_ocr({"file": base64.b64encode(b"%PDF").decode(), "fileType": 0}, pages)
        texts = [r["markdown"]["text"] for r in answer["result"]["layoutParsingResults"]]
        self.assertEqual(texts[0], "Mietvertrag")
        self.assertTrue(texts[1].startswith("OCR"))
        self.assertEqual(info, {"pages": 2, "ocr_pages": 1})

    def test_image_upload_is_one_page_with_mime(self):
        import base64
        answer, info = self.run_ocr({"file": base64.b64encode(b"\xff\xd8jpegdata").decode(), "fileType": 1})
        self.assertEqual(self.calls, ["image/jpeg"])
        self.assertEqual(info["ocr_pages"], 1)

    def test_vision_down_raises(self):
        import base64
        pages = [{"page": 1, "image": "AAAA"}]
        with self.assertRaises(RuntimeError):
            self.run_ocr({"file": base64.b64encode(b"%PDF").decode(), "fileType": 0}, pages, vision_ok=False)

    def test_parallel_pages_keep_order(self):
        import base64
        from gateway.ocr import layout_parsing
        pages = [{"page": i, "image": str(i)} if i % 2 else {"page": i, "text": f"T{i}"} for i in range(1, 9)]
        def slow_read(img, mime):          # later pages finish earlier
            time.sleep(0.02 * (9 - int(img)))
            return f"S{img}"
        t0 = time.time()
        answer, info = layout_parsing({"file": base64.b64encode(b"%PDF").decode()}, lambda: True,
                                      split_pdf=lambda d: pages, read_image=slow_read)
        texts = [r["markdown"]["text"] for r in answer["result"]["layoutParsingResults"]]
        self.assertEqual(texts, ["S1", "T2", "S3", "T4", "S5", "T6", "S7", "T8"])
        self.assertEqual(info, {"pages": 8, "ocr_pages": 4})
        self.assertLess(time.time() - t0, 0.3)   # sequentially it would be 0.32 s

    def test_empty_file_rejected(self):
        with self.assertRaises(ValueError):
            self.run_ocr({"file": "", "fileType": 0})


if __name__ == "__main__":
    unittest.main()

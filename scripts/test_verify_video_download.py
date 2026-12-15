#!/usr/bin/env python3
"""Unit checks for scripts/verify_video_download.py (no network)."""

from __future__ import annotations

import importlib.util
import sys
import tempfile
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parent
MODULE_PATH = ROOT / "verify_video_download.py"


def load_module():
    spec = importlib.util.spec_from_file_location("verify_video_download", MODULE_PATH)
    mod = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(mod)
    return mod


class VerifyVideoDownloadTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.mod = load_module()

    def test_format_selector_best(self):
        self.assertEqual(self.mod.format_selector(0), "bv*+ba[language^=en]/ba/b/best")

    def test_format_selector_4k(self):
        got = self.mod.format_selector(2160)
        self.assertEqual(
            got,
            "bv*[height<=2160]+ba[language^=en]/ba/b[height<=2160]/bv*+ba[language^=en]/ba/b/best",
        )
        self.assertNotIn("ba[height<=", got)
        self.assertIn("ba[language^=en]", got)

    def test_sha256_and_report(self):
        import hashlib

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "sample.bin"
            path.write_bytes(b"idm-verify")
            digest = self.mod.sha256_file(path)
            self.assertEqual(digest, hashlib.sha256(b"idm-verify").hexdigest())
            report = {
                "file": str(path),
                "sha256": digest,
                "share": {"provider": "gofile", "download_page": "https://gofile.io/d/x"},
            }
            out = self.mod.write_report(report, Path(tmp))
            self.assertTrue(out.is_file())
            self.assertIn("gofile", out.read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()

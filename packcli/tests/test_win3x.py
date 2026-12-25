"""Unit tests for eXoWin3x catalog loading, recipe parsing, and W3XSTART IO.SYS patching."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from packcli.recipe import load_recipe
from packcli.win3x import (
    normalize_win3x_collection,
    patch_iosys_w3xstart,
    scan_win3x_collection,
)


class TestWin3xBackend(unittest.TestCase):
    def test_patch_iosys_w3xstart(self) -> None:
        raw = b"\x00\x74\x03\xe9\xac\x00\x81\xff\x00\x04\x73\x06\xbe\x04\x00"
        patched, ok = patch_iosys_w3xstart(raw)
        self.assertTrue(ok)
        self.assertIn(b"\x81\xff\x00\x03\x73\x06", patched)
        self.assertNotIn(b"\x81\xff\x00\x04\x73\x06", patched)
        # Idempotent on already-patched IO.SYS
        patched2, ok2 = patch_iosys_w3xstart(patched)
        self.assertTrue(ok2)
        self.assertEqual(patched, patched2)

    def test_normalize_win3x_collection(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "eXoWin3x"
            zips = root / "eXo" / "eXoWin3x"
            (zips / "!win3x").mkdir(parents=True)
            self.assertEqual(normalize_win3x_collection(root).resolve(), root.resolve())
            self.assertEqual(normalize_win3x_collection(root / "eXo").resolve(), root.resolve())
            self.assertEqual(normalize_win3x_collection(zips).resolve(), root.resolve())

    def test_bundled_win3x_catalog_loads(self) -> None:
        entries = scan_win3x_collection()
        self.assertGreaterEqual(len(entries), 1100)
        by_short = {e["short_dir"].lower(): e for e in entries}
        self.assertIn("chch3x", by_short)
        self.assertEqual(by_short["chch3x"]["year"], "1991")
        self.assertTrue(any(e["has_cd"] for e in entries))
        self.assertTrue(any(e["favorite"] for e in entries))

    def test_win3x_recipe_parsing(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "w3x.yaml"
            p.write_text(
                'name: "Win3x Test"\n'
                "collection_type: exowin3x\n"
                'collection: "/tmp/w3x"\n'
                'output: "/tmp/out"\n'
                "games:\n"
                '  - "Chip\'s Challenge (1991)"\n'
                "options:\n"
                "  win3x_stream_vhd_mb: 8192\n"
                "  win3x_resume: true\n"
                "  fullscreen_ansi: true\n"
                "  overlay_delay: 1.5\n",
                encoding="utf-8",
            )
            r = load_recipe(p)
            self.assertEqual(r.collection_type, "exowin3x")
            self.assertEqual(r.win3x_stream_vhd_mb, 8192)
            self.assertTrue(r.win3x_resume)
            self.assertTrue(r.fullscreen_ansi)
            self.assertEqual(r.overlay_delay, 1.5)


if __name__ == "__main__":
    unittest.main()

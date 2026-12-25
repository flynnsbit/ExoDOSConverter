"""Unit tests for MiSTer Direct-ZIP SD Card Curator backend."""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from packcli.build import build_from_recipe
from packcli.config import converter_root
from packcli.direct_zip import (
    apply_mister_ini_config,
    estimate_direct_zip,
    resolve_direct_zip_destination,
)
from packcli.recipe import load_recipe


class TestDirectZipBackend(unittest.TestCase):
    def _make_fake_exodos(self, base: Path) -> Path:
        root = base / "eXoDOS"
        zips = root / "eXo" / "eXoDOS"
        dos = zips / "!dos"
        (dos / "DOOM").mkdir(parents=True)
        (dos / "mi1").mkdir(parents=True)
        (zips / "DOOM (1993).zip").write_bytes(b"PK\x03\x04" + b"D" * 4096)
        (zips / "Secret of Monkey Island, The (1990).zip").write_bytes(b"PK\x03\x04" + b"M" * 2048)
        (dos / "DOOM" / "dosbox.conf").write_text("[dosbox]\nmachine=svga_s3\n", encoding="utf-8")
        (dos / "mi1" / "dosbox.conf").write_text("[dosbox]\nmachine=svga_s3\n", encoding="utf-8")
        return root

    def _make_fake_exowin3x(self, base: Path) -> Path:
        root = base / "eXoWin3x"
        zips = root / "eXo" / "eXoWin3x"
        w3x = zips / "!win3x"
        (w3x / "chch3x").mkdir(parents=True)
        (zips / "Chip's Challenge (1991).zip").write_bytes(b"PK\x03\x04" + b"W" * 3072)
        (w3x / "chch3x" / "dosbox.conf").write_text("[dosbox]\nmemsize=32\n", encoding="utf-8")
        return root

    def test_destination_resolution(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            # 1. Staging folder
            stage = base / "MyPacks"
            stage.mkdir()
            d_stage = resolve_direct_zip_destination(stage, "exodos", "DOS Classics")
            self.assertEqual(d_stage.mode, "staging_folder")
            self.assertIsNone(d_stage.sd_root)
            self.assertEqual(
                d_stage.games_dir.resolve(),
                (stage / "direct_zip" / "DOS_Classics" / "games" / "Z486" / "eXoDOS").resolve(),
            )

            # 2. Real MiSTer SD root
            sd = base / "MISTER_SD"
            (sd / "_Computer").mkdir(parents=True)
            (sd / "MiSTer.ini").write_text("[MiSTer]\n", encoding="utf-8")
            d_sd = resolve_direct_zip_destination(sd, "exowin3x", "Ignored")
            self.assertEqual(d_sd.mode, "mister_sd_root")
            self.assertEqual(d_sd.sd_root.resolve(), sd.resolve())
            self.assertEqual(
                d_sd.games_dir.resolve(),
                (sd / "games" / "Z486" / "eXoWin3x").resolve(),
            )

            # 3. Picking games/Z486 inside SD root still finds sd_root
            z486 = sd / "games" / "Z486"
            z486.mkdir(parents=True)
            d_z486 = resolve_direct_zip_destination(z486, "exodos", "")
            self.assertEqual(d_z486.mode, "mister_z486_dir")
            self.assertEqual(d_z486.sd_root.resolve(), sd.resolve())
            self.assertEqual(d_z486.games_dir.resolve(), (z486 / "eXoDOS").resolve())

    def test_staging_export_exodos_and_win3x(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            exo = self._make_fake_exodos(base)
            w3x = self._make_fake_exowin3x(base)
            out = base / "out"

            # eXoDOS staging recipe
            r_dos_path = base / "dos.yaml"
            r_dos_path.write_text(
                f'name: "DOS Sampler"\n'
                f"collection_type: exodos\n"
                f'collection: "{exo}"\n'
                f'output: "{out}"\n'
                f"games:\n"
                f'  - "DOOM (1993)"\n'
                f'  - "Missing Game (1999)"\n'
                f"options:\n"
                f"  output_format: direct_zip\n"
                f"  direct_zip_cache_gb: 64\n",
                encoding="utf-8",
            )
            r_dos = load_recipe(r_dos_path)
            self.assertEqual(r_dos.output_format, "direct_zip")
            self.assertEqual(r_dos.direct_zip_cache_gb, 64)
            self.assertEqual(build_from_recipe(r_dos), 0)

            stage_root = out / "direct_zip" / "DOS_Sampler"
            exported_zip = stage_root / "games" / "Z486" / "eXoDOS" / "DOOM (1993).zip"
            exported_conf = stage_root / "games" / "Z486" / "eXoDOS" / "!dos" / "DOOM" / "dosbox.conf"
            self.assertEqual(exported_zip.read_bytes(), (exo / "eXo" / "eXoDOS" / "DOOM (1993).zip").read_bytes())
            self.assertTrue(exported_conf.is_file())
            self.assertIn("[flynnsbit/exodos]", (stage_root / "downloader_exodos_snippet.ini").read_text())
            self.assertIn("exodos_cache_gb=64", (stage_root / "MiSTer_exodos_snippet.ini").read_text())
            manifest = json.loads((stage_root / "direct_zip_manifest.json").read_text())
            self.assertEqual(manifest["exported_count"], 1)
            self.assertEqual(manifest["missing_count"], 1)

            # eXoWin3x staging recipe
            r_w3x_path = base / "w3x.yaml"
            r_w3x_path.write_text(
                f'name: "Win3x Mini"\n'
                f"collection_type: exowin3x\n"
                f'collection: "{w3x}"\n'
                f'output: "{out}"\n'
                f"games:\n"
                f'  - "Chip\'s Challenge (1991)"\n'
                f"options:\n"
                f"  output_format: direct_zip\n",
                encoding="utf-8",
            )
            self.assertEqual(build_from_recipe(load_recipe(r_w3x_path)), 0)
            w3x_zip = out / "direct_zip" / "Win3x_Mini" / "games" / "Z486" / "eXoWin3x" / "Chip's Challenge (1991).zip"
            w3x_conf = out / "direct_zip" / "Win3x_Mini" / "games" / "Z486" / "eXoWin3x" / "!win3x" / "chch3x" / "dosbox.conf"
            self.assertTrue(w3x_zip.is_file())
            self.assertTrue(w3x_conf.is_file())

    def test_direct_sd_export_ini_merge_idempotent_and_safe_prune(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            exo = self._make_fake_exodos(base)
            sd = base / "MISTER"
            (sd / "games" / "Z486" / "eXoDOS").mkdir(parents=True)
            (sd / "MiSTer.ini").write_text("[MiSTer]\nforced_scandoubler=0\n", encoding="utf-8")
            (sd / "downloader.ini").write_text("[distribution_mister]\ndb_url = https://example.com\n", encoding="utf-8")
            # Protected base container + old unselected game
            (sd / "games" / "Z486" / "eXoDOS" / "exodos_base.zip").write_bytes(b"BASE")
            (sd / "games" / "Z486" / "eXoDOS" / "Old Unwanted Game (1992).zip").write_bytes(b"OLD")

            r_path = base / "sd.yaml"
            r_path.write_text(
                f'name: "SD Direct"\n'
                f"collection_type: exodos\n"
                f'collection: "{exo}"\n'
                f'output: "{sd}"\n'
                f"games:\n"
                f'  - "DOOM (1993)"\n'
                f"options:\n"
                f"  output_format: direct_zip\n"
                f"  direct_zip_cache_gb: 32\n"
                f"  direct_zip_configure_ini: true\n"
                f"  direct_zip_skip_existing: true\n"
                f"  direct_zip_prune: true\n",
                encoding="utf-8",
            )
            self.assertEqual(build_from_recipe(load_recipe(r_path)), 0)

            # Verify files & safe prune
            gdir = sd / "games" / "Z486" / "eXoDOS"
            self.assertTrue((gdir / "DOOM (1993).zip").is_file())
            self.assertTrue((gdir / "exodos_base.zip").is_file())
            self.assertFalse((gdir / "Old Unwanted Game (1992).zip").exists())

            # Verify backups + ini merge
            self.assertTrue((sd / "MiSTer.ini.bak").is_file())
            self.assertTrue((sd / "downloader.ini.bak").is_file())
            mi_txt = (sd / "MiSTer.ini").read_text()
            dl_txt = (sd / "downloader.ini").read_text()
            self.assertIn("[eXoDOS]", mi_txt)
            self.assertIn("[eXoWin3x]", mi_txt)
            self.assertIn("[Z486]", mi_txt)
            self.assertIn("[flynnsbit/exodos]", dl_txt)

            # Second run: idempotent ini + skips existing ZIP
            ini2 = apply_mister_ini_config(sd, cache_gb=32)
            self.assertEqual(ini2["downloader_ini"], "already configured")
            self.assertEqual(ini2["mister_ini"], "already configured")
            self.assertEqual(mi_txt.count("[eXoDOS]"), 1)

            est = estimate_direct_zip(
                ["DOOM (1993)", "Secret of Monkey Island, The (1990)"],
                collection_dir=exo,
                collection_type="exodos",
                output_dir=sd,
                cache_gb=32,
            )
            self.assertEqual(est["matched_count"], 2)
            self.assertEqual(est["already_present_count"], 1)
            self.assertEqual(est["dest_mode"], "mister_sd_root")
            self.assertGreater(est["dest_free_bytes"], 0)

    def test_cli_direct_zip_estimate(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            exo = self._make_fake_exodos(base)
            games_file = base / "games.txt"
            games_file.write_text("DOOM (1993)\nSecret of Monkey Island, The (1990)\n", encoding="utf-8")
            res = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "packcli",
                    "direct-zip-estimate",
                    "--collection",
                    str(exo),
                    "--collection-type",
                    "exodos",
                    "--output",
                    str(base / "out"),
                    "--cache-gb",
                    "32",
                    "--games-file",
                    str(games_file),
                ],
                cwd=str(converter_root()),
                capture_output=True,
                text=True,
                check=True,
            )
            payload = json.loads(res.stdout)
            self.assertEqual(payload["matched_count"], 2)
            self.assertEqual(payload["total_zip_bytes"], 4100 + 2052)
            self.assertEqual(payload["conf_found_count"], 2)


if __name__ == "__main__":
    unittest.main()

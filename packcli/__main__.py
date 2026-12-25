#!/usr/bin/env python3
"""mister-pack CLI: doctor | resolve | build | rebuild-vhd."""

from __future__ import annotations

import argparse
import sys


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        prog="mister-pack",
        description="Build MiSTer eXoDOS packs (recipe → convert → VHD)",
    )
    sub = parser.add_subparsers(dest="cmd", required=True)

    sub.add_parser("doctor", help="Check collection, dosforge, payloads, dosassets")

    p_setup = sub.add_parser(
        "setup",
        help="Install/update open-source dosforge + ExoDOSConverter (not eXoDOS games)",
    )
    p_setup.add_argument(
        "--force",
        action="store_true",
        help="Reinstall/update even if already current (converter: hard reset to origin/master)",
    )
    p_setup.add_argument(
        "--converter-dir",
        default="",
        help="Where to clone/update ExoDOSConverter (default: this tree or ~/Projects/ExoDOSConverter)",
    )
    p_setup.add_argument(
        "--collection",
        default="",
        help="User eXoDOS root path (saved to config; never downloaded)",
    )
    p_setup.add_argument(
        "--dosassets",
        default="",
        help="User dosassets path (saved to config; never downloaded)",
    )
    p_setup.add_argument(
        "--audio",
        choices=("sb", "gus"),
        default=None,
        help="Default AUTOEXEC audio mode to save in config",
    )
    p_setup.add_argument(
        "--skip-dosforge",
        action="store_true",
        help="Only update ExoDOSConverter",
    )
    p_setup.add_argument(
        "--skip-converter",
        action="store_true",
        help="Only update dosforge",
    )

    p_res = sub.add_parser("resolve", help="Fuzzy-match game titles")
    p_res.add_argument("query", nargs="+", help="Search string(s)")
    p_res.add_argument("--limit", type=int, default=15)

    p_build = sub.add_parser("build", help="Build pack from recipe YAML or .sel")
    p_build.add_argument(
        "-f",
        "--recipe",
        required=True,
        help="Path to recipe.yaml or selection .sel",
    )

    p_reb = sub.add_parser(
        "rebuild-vhd", help="Rebuild VHD from existing pack games/ + mymenu/"
    )
    p_reb.add_argument("pack_dir", help="Pack directory containing games/ and mymenu/")
    p_reb.add_argument(
        "--boot",
        default="auto",
        help="auto|msdos622|freedos (default auto)",
    )
    p_reb.add_argument("--name", default="", help="Build/VHD name override")
    p_reb.add_argument("--dosassets", default="", help="dosassets path override")
    p_reb.add_argument(
        "--audio",
        choices=("sb", "gus"),
        default=None,
        help="AUTOEXEC audio: sb or gus (default: user config / sb)",
    )
    p_reb.add_argument(
        "--target",
        choices=("mister", "picomem", "picogus", "picoide"),
        default=None,
        help="Hardware target for boot/CD helpers (default: config / mister)",
    )

    p_patch = sub.add_parser(
        "patch-autoexec",
        help="Patch AUTOEXEC on existing VHD (SB or GUS + matching PMINIT)",
    )
    p_patch.add_argument("vhd", help="Path to .vhd")
    p_patch.add_argument(
        "--audio",
        choices=("sb", "gus"),
        default=None,
        help="sb: BLASTER + PMINIT /SB 1; gus: ULTRASND + PMINIT /GUS 1 "
        "(default: config/env or sb)",
    )
    p_patch.add_argument(
        "--target",
        choices=("mister", "picomem", "picogus", "picoide"),
        default=None,
        help="Hardware target for init lines (default: config / mister)",
    )
    p_patch.add_argument(
        "--no-gus",
        action="store_true",
        help="Deprecated: same as --audio sb",
    )

    p_w3x = sub.add_parser(
        "win3x-catalog",
        help="Scan an eXoWin3x collection and output JSON catalog metadata",
    )
    p_w3x.add_argument(
        "--collection",
        default="",
        help="Path to eXoWin3x root folder (optional; falls back to bundled CSV/metadata)",
    )

    p_dze = sub.add_parser(
        "direct-zip-estimate",
        help="Estimate selected untouched .zip sizes & destination free space (JSON)",
    )
    p_dze.add_argument("--collection", required=True, help="eXoDOS or eXoWin3x folder")
    p_dze.add_argument(
        "--collection-type",
        default="exodos",
        choices=("exodos", "exowin3x"),
        help="Collection type",
    )
    p_dze.add_argument("--output", default="", help="Destination SD root or staging folder")
    p_dze.add_argument("--pack-name", default="", help="Pack name for staging folder preview")
    p_dze.add_argument("--cache-gb", type=int, default=32, help="MiSTer LRU cache budget (GB)")
    p_dze.add_argument(
        "--games-file",
        default="",
        help="UTF-8 file with one selected game title per line (or read from stdin)",
    )

    p_dzi = sub.add_parser(
        "direct-zip-apply-ini",
        help="Safely merge [flynnsbit/exodos] into downloader.ini and core sections into MiSTer.ini",
    )
    p_dzi.add_argument("--sd-root", required=True, help="MiSTer SD card root (/media/fat)")
    p_dzi.add_argument("--cache-gb", type=int, default=32, help="MiSTer LRU cache budget (GB)")

    args = parser.parse_args(argv)

    if args.cmd == "doctor":
        from packcli.doctor import run_doctor

        return run_doctor()
    if args.cmd == "setup":
        from packcli.setup_prereqs import run_setup

        return run_setup(
            force=args.force,
            converter_dir=args.converter_dir or None,
            collection=args.collection or None,
            dosassets=args.dosassets or None,
            audio=args.audio,
            skip_dosforge=args.skip_dosforge,
            skip_converter=args.skip_converter,
        )
    if args.cmd == "resolve":
        from packcli.resolve import run_resolve

        return run_resolve(args.query, limit=args.limit)
    if args.cmd == "build":
        from packcli.build import run_build

        return run_build(args.recipe)
    if args.cmd == "rebuild-vhd":
        from packcli.rebuild import run_rebuild

        return run_rebuild(
            args.pack_dir,
            boot=args.boot,
            name=args.name,
            dosassets=args.dosassets,
            audio=args.audio or "",
            target=args.target or "",
        )
    if args.cmd == "patch-autoexec":
        from packcli.patch_autoexec import run_patch_autoexec

        audio = args.audio
        if audio is None and args.no_gus:
            audio = "sb"
        return run_patch_autoexec(
            args.vhd, audio=audio, target=args.target or None
        )
    if args.cmd == "win3x-catalog":
        from packcli.win3x import run_win3x_catalog

        return run_win3x_catalog(args.collection)
    if args.cmd == "direct-zip-estimate":
        from packcli.direct_zip import run_direct_zip_estimate

        return run_direct_zip_estimate(
            collection=args.collection,
            collection_type=args.collection_type,
            output=args.output,
            pack_name=args.pack_name,
            cache_gb=args.cache_gb,
            games_file=args.games_file,
        )
    if args.cmd == "direct-zip-apply-ini":
        from packcli.direct_zip import run_direct_zip_apply_ini

        return run_direct_zip_apply_ini(
            sd_root=args.sd_root,
            cache_gb=args.cache_gb,
        )
    parser.print_help()
    return 2


if __name__ == "__main__":
    raise SystemExit(main())

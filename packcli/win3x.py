"""eXoWin3x catalog discovery, W3XSTART DOS 7.1 bootstrap, and VHD pack builder bridge."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import zipfile
from pathlib import Path
from typing import Any

from packcli.config import converter_root
from packcli.recipe import PackRecipe

# Verified W3XSTART 3-byte/1-byte patch in MS-DOS 7.1 (Win95 OSR2 / Win98) IO.SYS:
#   Original: 81 FF 00 04 73 06  (CMP DI, 0400h; JAE +6)
#   Patched:  81 FF 00 03 73 06  (CMP DI, 0300h; JAE +6)
_IOSYS_W3X_ORIG = b"\x81\xff\x00\x04\x73\x06"
_IOSYS_W3X_PATCH = b"\x81\xff\x00\x03\x73\x06"


def patch_iosys_w3xstart(data: bytes) -> tuple[bytes, bool]:
    """Apply the MS-DOS 7.1 W3XSTART IO.SYS patch so Windows 3.1 WIN /3 boots cleanly."""
    if _IOSYS_W3X_PATCH in data:
        return data, True
    if _IOSYS_W3X_ORIG in data:
        return data.replace(_IOSYS_W3X_ORIG, _IOSYS_W3X_PATCH, 1), True
    return data, False


def normalize_win3x_collection(raw: str | Path) -> Path:
    """Normalize an eXoWin3x folder path (accepts root, eXo/, or eXo/eXoWin3x/)."""
    text = str(raw or "").strip()
    if not text:
        return Path("")
    p = Path(os.path.abspath(os.path.expanduser(text)))
    for sub in ("eXoWin3x", "eXoWin3X"):
        if (p / "eXo" / sub).is_dir():
            return p
    if (p / "!win3x").is_dir():
        if p.parent.name.lower() == "exo":
            return p.parent.parent
        return p
    if p.name.lower() == "exo":
        for sub in ("eXoWin3x", "eXoWin3X"):
            if (p / sub).is_dir():
                return p.parent
    return p


def resolve_win3x_dirs(collection_root: Path) -> tuple[Path, Path, Path]:
    """Return ``(exo_root, zips_dir, conf_root)`` for an eXoWin3x collection."""
    root = normalize_win3x_collection(collection_root)
    for sub in ("eXoWin3x", "eXoWin3X"):
        zdir = root / "eXo" / sub
        if zdir.is_dir():
            return root, zdir, zdir / "!win3x"
    zdir = root / "eXo" / "eXoWin3x"
    return root, zdir, zdir / "!win3x"


def _win3x_cache_root() -> Path:
    env_dir = (os.environ.get("EXOWIN3X_CACHE_DIR") or "").strip()
    if env_dir:
        return Path(env_dir).expanduser()
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Caches" / "eXoDOS Toolkit" / "win3x"
    if sys.platform == "win32":
        base = Path(os.environ.get("LOCALAPPDATA") or tempfile.gettempdir())
        return base / "eXoDOS Toolkit" / "win3x"
    return Path.home() / ".cache" / "exodos-toolkit" / "win3x"


def _is_valid_dos71_base(path: Path) -> bool:
    return (
        path.is_dir()
        and (path / "mbr.bin").is_file()
        and (path / "vbr0.bin").is_file()
        and (path / "vbr2.bin").is_file()
        and (path / "root" / "IO.SYS").is_file()
    )


def _overlay_mister_drivers_and_mymenu(root_dir: Path, conv_root: Path) -> None:
    """Populate C:\\DRIVERS\\ and C:\\MYMENU\\ from ExoDOSConverter bundled payloads."""
    drivers_dir = root_dir / "DRIVERS"
    drivers_dir.mkdir(parents=True, exist_ok=True)
    mymenu_dir = root_dir / "MYMENU"
    mymenu_dir.mkdir(parents=True, exist_ok=True)
    dos_dir = root_dir / "DOS"
    dos_dir.mkdir(parents=True, exist_ok=True)

    # Extract essential drivers from data/mister/boot-c.zip if missing
    boot_c = conv_root / "data" / "mister" / "boot-c.zip"
    if boot_c.is_file():
        want_prefixes = ("drivers/vide-cdd.sys", "drivers/shsucdx.com", "drivers/sbctl.exe",
                         "drivers/imgset.exe", "drivers/xcdrom.sys", "drivers/cutepack/")
        with zipfile.ZipFile(boot_c, "r") as zf:
            for info in zf.infolist():
                if info.is_dir():
                    continue
                low = info.filename.lower()
                if any(low == p or low.startswith(p) for p in want_prefixes):
                    dst = root_dir / Path(*info.filename.split("/"))
                    if not dst.exists():
                        dst.parent.mkdir(parents=True, exist_ok=True)
                        dst.write_bytes(zf.read(info))

    # Overlay latest IMGTRY.BAT and SUBST.EXE
    imgtry = conv_root / "data" / "mister" / "IMGTRY.BAT"
    if imgtry.is_file():
        shutil.copy2(imgtry, drivers_dir / "IMGTRY.BAT")
    subst = conv_root / "data" / "native" / "hw" / "SUBST.EXE"
    if subst.is_file():
        shutil.copy2(subst, dos_dir / "SUBST.EXE")

    # Extract MYMENU/ from data/mister/distro.zip if MYMENU.EXE missing
    distro_zip = conv_root / "data" / "mister" / "distro.zip"
    if distro_zip.is_file() and not (mymenu_dir / "MYMENU.EXE").is_file():
        with zipfile.ZipFile(distro_zip, "r") as zf:
            for info in zf.infolist():
                low = info.filename.lower()
                if not low.startswith("mymenu/") or info.is_dir():
                    continue
                if low.startswith("mymenu/gameansi/"):
                    continue
                rel_parts = info.filename.split("/")[1:]
                if not rel_parts:
                    continue
                dst = mymenu_dir / Path(*rel_parts)
                dst.parent.mkdir(parents=True, exist_ok=True)
                dst.write_bytes(zf.read(info))


def _extract_from_exowin3x_base_zip(base_zip: Path, dest_dir: Path, conv_root: Path) -> Path:
    """Populate a dos71_base directory from exowin3x_base.zip + ExoDOSConverter MYMENU/DRIVERS."""
    tmp_dir = dest_dir.parent / (dest_dir.name + ".tmp")
    shutil.rmtree(tmp_dir, ignore_errors=True)
    root_dir = tmp_dir / "root"
    root_dir.mkdir(parents=True, exist_ok=True)

    with zipfile.ZipFile(base_zip, "r") as zf:
        for info in zf.infolist():
            if info.is_dir():
                continue
            rel = info.filename.strip("/")
            low = rel.lower()
            data = zf.read(info)
            if low in ("_boot/mbr.bin", "mbr.bin"):
                (tmp_dir / "mbr.bin").write_bytes(data)
            elif low in ("_boot/vbr0.bin", "vbr0.bin"):
                (tmp_dir / "vbr0.bin").write_bytes(data)
            elif low in ("_boot/vbr2.bin", "vbr2.bin"):
                (tmp_dir / "vbr2.bin").write_bytes(data)
            elif low.startswith("_"):
                continue
            else:
                if low == "io.sys":
                    data, _ = patch_iosys_w3xstart(data)
                dst = root_dir / Path(*rel.split("/"))
                dst.parent.mkdir(parents=True, exist_ok=True)
                dst.write_bytes(data)

    _overlay_mister_drivers_and_mymenu(root_dir, conv_root)
    if not _is_valid_dos71_base(tmp_dir):
        shutil.rmtree(tmp_dir, ignore_errors=True)
        raise RuntimeError(f"Incomplete boot archive: {base_zip}")
    shutil.rmtree(dest_dir, ignore_errors=True)
    tmp_dir.replace(dest_dir)
    return dest_dir


def _build_dos71_base_via_dosforge(dosassets: str, dest_dir: Path, conv_root: Path) -> Path:
    """Synthesize a clean W3XSTART-patched MS-DOS 7.1 FAT32 dos71_base once via dosforge."""
    from dosforgevhd import DosforgeVhdBuilder

    dosforge_bin = DosforgeVhdBuilder._resolveExecutable({})
    if not dosforge_bin:
        raise RuntimeError(
            "dosforge CLI not found; cannot synthesize MS-DOS 7.1 base from w95/Boot.img."
        )

    mcopy = shutil.which("mcopy") or "/opt/homebrew/bin/mcopy"
    print("Preparing MS-DOS 7.1 W3XSTART boot base from your Win95 OSR2 Boot.img (one-time cache)…", flush=True)
    with tempfile.TemporaryDirectory(prefix="w3x_dos71_") as td:
        td_p = Path(td)
        empty_payload = td_p / "empty"
        empty_payload.mkdir()
        tmp_vhd = td_p / "dos71_seed.vhd"
        env = os.environ.copy()
        if dosassets:
            env["DOSFORGE_DOSASSETS_DIR"] = dosassets
        cmd = [
            dosforge_bin,
            "create",
            "--output",
            str(tmp_vhd),
            "--size",
            "64M",
            "--format",
            "fat32",
            "--boot-mode",
            "msdos71",
            "--payload",
            str(empty_payload),
        ]
        res = subprocess.run(cmd, env=env, capture_output=True, text=True)
        if res.returncode != 0 or not tmp_vhd.is_file():
            detail = (res.stderr or res.stdout or "").strip().splitlines()
            tail = detail[-1] if detail else f"exit {res.returncode}"
            raise RuntimeError(f"dosforge MS-DOS 7.1 bootstrap failed: {tail}")

        # Parse MBR partition 1 LBA offset & extract MBR, VBR0, VBR2
        import struct

        raw = tmp_vhd.read_bytes()
        mbr = raw[0:512]
        lba_start = struct.unpack_from("<I", mbr, 446 + 8)[0]
        part_off = lba_start * 512
        vbr0 = raw[part_off : part_off + 512]
        vbr2 = raw[part_off + 1024 : part_off + 1536]

        tmp_base = dest_dir.parent / (dest_dir.name + ".tmp")
        shutil.rmtree(tmp_base, ignore_errors=True)
        root_dir = tmp_base / "root"
        root_dir.mkdir(parents=True, exist_ok=True)
        (tmp_base / "mbr.bin").write_bytes(mbr)
        (tmp_base / "vbr0.bin").write_bytes(vbr0)
        (tmp_base / "vbr2.bin").write_bytes(vbr2)

        # Copy all files from FAT32 partition via mcopy
        img_spec = f"{tmp_vhd}@@{part_off}"
        subprocess.check_call(
            [mcopy, "-i", img_spec, "-s", "-o", "-n", "::/", str(root_dir)],
            stdout=subprocess.DEVNULL,
        )

        # Normalize IO.SYS / MSDOS.SYS / COMMAND.COM casing & apply W3XSTART patch
        for entry in list(root_dir.iterdir()):
            if entry.is_file() and entry.name.upper() in ("IO.SYS", "MSDOS.SYS", "COMMAND.COM"):
                upper_dst = root_dir / entry.name.upper()
                if entry != upper_dst:
                    entry.rename(upper_dst)
        io_sys = root_dir / "IO.SYS"
        if not io_sys.is_file():
            raise RuntimeError("MS-DOS 7.1 bootstrap produced no IO.SYS.")
        patched_io, patched_ok = patch_iosys_w3xstart(io_sys.read_bytes())
        if not patched_ok:
            print(
                "  <WARNING> Could not locate Win95 OSR2 version check in IO.SYS; WIN /3 may require W3XSTART.",
                flush=True,
            )
        io_sys.write_bytes(patched_io)

        # Ensure HIMEM.SYS / EMM386.EXE / SETVER.EXE live under DOS/ as well
        dos_sub = root_dir / "DOS"
        dos_sub.mkdir(exist_ok=True)
        for sup in ("HIMEM.SYS", "EMM386.EXE", "SETVER.EXE"):
            for p in list(root_dir.rglob("*")):
                if p.is_file() and p.name.upper() == sup and not (dos_sub / sup).is_file():
                    shutil.copy2(p, dos_sub / sup)
                    break

        _overlay_mister_drivers_and_mymenu(root_dir, conv_root)
        if not _is_valid_dos71_base(tmp_base):
            shutil.rmtree(tmp_base, ignore_errors=True)
            raise RuntimeError("Synthesized MS-DOS 7.1 base is incomplete.")
        shutil.rmtree(dest_dir, ignore_errors=True)
        tmp_base.replace(dest_dir)
        return dest_dir


def ensure_dos71_base(dosassets: str = "", conv_root: Path | None = None) -> Path:
    """Locate or prepare a W3XSTART-patched MS-DOS 7.1 FAT32 base tree for eXoWin3x."""
    conv = conv_root or converter_root()
    cache_dir = _win3x_cache_root()
    cache_dir.mkdir(parents=True, exist_ok=True)
    cached_base = cache_dir / "dos71_base"

    # 1. Explicit env override or pre-staged dos71_base directory
    dir_candidates: list[Path] = []
    env_base = (os.environ.get("EXOWIN3X_DOS71_BASE") or "").strip()
    if env_base:
        dir_candidates.append(Path(env_base).expanduser())
    if dosassets:
        da = Path(dosassets).expanduser()
        dir_candidates.extend([da, da / "dos71_base", da / "win3x_base"])
    dir_candidates.extend([
        cached_base,
        Path.home() / ".exodos-toolkit" / "dosassets" / "dos71_base",
    ])
    for cand in dir_candidates:
        if _is_valid_dos71_base(cand):
            return cand

    # 2. Pre-built exowin3x_base.zip (from z486_MiSTer Downloader or dosassets)
    zip_candidates: list[Path] = []
    if dosassets:
        da = Path(dosassets).expanduser()
        if da.is_file() and da.suffix.lower() == ".zip":
            zip_candidates.append(da)
        elif da.is_dir():
            zip_candidates.append(da / "exowin3x_base.zip")
    zip_candidates.extend([
        conv / "data" / "mister" / "exowin3x_base.zip",
        Path.home() / ".exodos-toolkit" / "dosassets" / "exowin3x_base.zip",
        Path.home() / "Projects" / "z486_MiSTer" / "releases" / "exowin3x_base.zip",
    ])
    for zc in zip_candidates:
        if zc.is_file():
            return _extract_from_exowin3x_base_zip(zc, cached_base, conv)

    # 3. Auto-synthesize from user's Win95 OSR2 Boot.img via dosforge (cached for future builds!)
    return _build_dos71_base_via_dosforge(dosassets, cached_base, conv)


def _load_bundled_win3x_catalog(conv_root: Path) -> list[dict[str, Any]]:
    """Load bundled data/eXoWin3xv2.csv + data/eXoWin3xv2_metadata.tsv."""
    csv_path = conv_root / "data" / "eXoWin3xv2.csv"
    tsv_path = conv_root / "data" / "eXoWin3xv2_metadata.tsv"
    if not csv_path.is_file():
        return []

    meta: dict[str, dict[str, Any]] = {}
    if tsv_path.is_file():
        for idx, line in enumerate(tsv_path.read_text(encoding="utf-8", errors="ignore").splitlines()):
            if idx == 0 and line.startswith("dosname\t"):
                continue
            cols = line.split("\t")
            if len(cols) < 3:
                continue
            key = cols[0].strip().lower()
            if not key:
                continue
            genres = [g.strip() for g in cols[1].split("|") if g.strip()]
            has_cd = cols[2].strip() == "1"
            year = cols[3].strip() if len(cols) >= 4 else ""
            fav = len(cols) >= 5 and cols[4].strip() == "1"
            rank = int(cols[5].strip()) if len(cols) >= 6 and cols[5].strip().isdigit() else None
            rating = float(cols[6].strip()) if len(cols) >= 7 and cols[6].strip() else None
            in_top = len(cols) >= 8 and cols[7].strip() == "1"
            playlists = [p.strip() for p in cols[8].split("|") if p.strip()] if len(cols) >= 9 else []
            meta[key] = {
                "genres": genres,
                "has_cd": has_cd,
                "year": year,
                "favorite": fav,
                "community_rank": rank,
                "rating": rating,
                "in_top_pack": in_top,
                "playlists": playlists,
            }

    games: list[dict[str, Any]] = []
    for raw in csv_path.read_text(encoding="utf-8", errors="ignore").splitlines():
        ln = raw.strip()
        if not ln or ln.startswith("#") or ";" not in ln:
            continue
        title, short_dir = ln.split(";", 1)
        title = title.strip()
        short_dir = short_dir.strip()
        if not title or not short_dir:
            continue
        m_yr = re.search(r"\((\d{4})\)\s*$", title)
        year = m_yr.group(1) if m_yr else ""
        clean_title = re.sub(r"\s*\(\d{4}\)\s*$", "", title).strip() or title
        m = meta.get(short_dir.lower(), {})
        games.append({
            "catalog_title": title,
            "title": clean_title,
            "short_dir": short_dir,
            "zip_name": f"{title}.zip",
            "year": m.get("year") or year,
            "genres": m.get("genres") or [],
            "genre": "; ".join(m.get("genres") or []),
            "has_cd": bool(m.get("has_cd", False)),
            "favorite": bool(m.get("favorite", False)),
            "community_rank": m.get("community_rank"),
            "rating": m.get("rating"),
            "in_top_pack": bool(m.get("in_top_pack", False)),
            "playlists": m.get("playlists") or [],
        })
    return games


def scan_win3x_collection(collection_dir: str | Path = "", conv_root: Path | None = None) -> list[dict[str, Any]]:
    """Build full eXoWin3x catalog enriched with on-disk zip filenames when mounted."""
    conv = conv_root or converter_root()
    entries = _load_bundled_win3x_catalog(conv)
    if not collection_dir:
        return entries

    _, zips_dir, conf_root = resolve_win3x_dirs(Path(collection_dir))
    if not zips_dir.is_dir():
        return entries

    # Index actual .zip files on disk (case-insensitive stem -> real filename)
    disk_zips: dict[str, str] = {}
    for p in zips_dir.iterdir():
        if p.is_file() and p.suffix.lower() == ".zip":
            disk_zips[p.stem.lower()] = p.name

    # Index !win3x/<ShortDir>/<Name>.bat -> short_dir mapping for custom/newer titles
    bat_to_short: dict[str, str] = {}
    if conf_root.is_dir():
        for sd in conf_root.iterdir():
            if not sd.is_dir():
                continue
            for bf in sd.iterdir():
                if bf.is_file() and bf.suffix.lower() == ".bat" and bf.stem.lower() not in ("install", "exception", "altlauncher"):
                    bat_to_short[bf.stem.lower()] = sd.name

    seen_shorts: set[str] = set()
    for item in entries:
        seen_shorts.add(item["short_dir"].lower())
        cat_stem = item["catalog_title"].lower()
        if cat_stem in disk_zips:
            item["zip_name"] = disk_zips[cat_stem]
            item["on_disk"] = True
        else:
            item["on_disk"] = False

    # Include any extra on-disk zips not in bundled CSV
    for stem_low, real_zip in sorted(disk_zips.items()):
        sdir = bat_to_short.get(stem_low)
        if not sdir or sdir.lower() in seen_shorts:
            continue
        seen_shorts.add(sdir.lower())
        stem = Path(real_zip).stem
        m_yr = re.search(r"\((\d{4})\)\s*$", stem)
        year = m_yr.group(1) if m_yr else ""
        clean_title = re.sub(r"\s*\(\d{4}\)\s*$", "", stem).strip() or stem
        entries.append({
            "catalog_title": stem,
            "title": clean_title,
            "short_dir": sdir,
            "zip_name": real_zip,
            "year": year,
            "genres": [],
            "genre": "",
            "has_cd": False,
            "favorite": False,
            "community_rank": None,
            "rating": None,
            "in_top_pack": False,
            "playlists": [],
            "on_disk": True,
        })

    return entries


def run_win3x_catalog(collection_dir: str = "") -> int:
    entries = scan_win3x_collection(collection_dir)
    print(json.dumps(entries))
    return 0


def _safe_pack_name(name: str) -> str:
    cleaned = re.sub(r'[/\\:?%*|"\'<>(),]', "_", name)
    squashed = "_".join(cleaned.split())
    return squashed or "eXoWin3x_Pack"


def build_win3x_from_recipe(recipe: PackRecipe) -> int:
    """Build a bootable FAT32 MS-DOS 7.1 + Windows 3.1 S3 Accel VHD pack from a PackRecipe."""
    from packcli.build import _choose_work_parent

    conv = converter_root()
    scripts_dir = conv / "scripts"
    if str(scripts_dir) not in sys.path:
        sys.path.insert(0, str(scripts_dir))
    import win3x_pack_builder as wpb

    exo_root, zips_dir, conf_root = resolve_win3x_dirs(Path(recipe.collection))
    if not recipe.collection or not zips_dir.is_dir():
        print(
            f"ERROR: eXoWin3x collection not found (expected eXo/eXoWin3x under '{recipe.collection}')",
            file=sys.stderr,
        )
        return 1
    if not recipe.games:
        print("ERROR: recipe has no games", file=sys.stderr)
        return 1

    # Match requested games against scanned collection
    catalog = scan_win3x_collection(exo_root, conv)
    by_cat_title = {c["catalog_title"].lower(): c for c in catalog}
    by_clean_title = {c["title"].lower(): c for c in catalog}
    by_short = {c["short_dir"].lower(): c for c in catalog}

    selected: list[dict[str, Any]] = []
    missing: list[str] = []
    missing_zips: list[str] = []
    for req in recipe.games:
        key = req.strip().lower()
        clean_key = re.sub(r"\s*\(\d{4}\)\s*$", "", key).strip()
        hit = by_cat_title.get(key) or by_clean_title.get(key) or by_clean_title.get(clean_key) or by_short.get(key)
        if not hit:
            missing.append(req)
            continue
        zp = zips_dir / hit["zip_name"]
        if not zp.is_file():
            missing_zips.append(hit["zip_name"])
            continue
        selected.append(hit)

    if missing:
        print(f"ERROR: {len(missing)} eXoWin3x game(s) not found in catalog: {missing[:5]}", file=sys.stderr)
        return 1
    if missing_zips:
        print(
            f"ERROR: {len(missing_zips)} eXoWin3x archive(s) missing in {zips_dir}: {missing_zips[:5]}",
            file=sys.stderr,
        )
        return 1

    try:
        dos71_base = ensure_dos71_base(recipe.dosassets, conv)
    except Exception as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1

    wpb.configure_paths(
        collection=exo_root,
        dos_base=dos71_base,
        dosassets=recipe.dosassets or None,
    )

    out_root = Path(os.path.abspath(recipe.output))
    out_root.mkdir(parents=True, exist_ok=True)
    safe_name = _safe_pack_name(recipe.name)
    final_parent = out_root / "exowin3x"
    final_parent.mkdir(parents=True, exist_ok=True)

    streaming_mb = max(0, int(recipe.win3x_stream_vhd_mb or 0))
    resume = bool(recipe.win3x_resume)
    work_parent, staged_on_local_ssd = _choose_work_parent(str(out_root))

    if streaming_mb > 0 or resume:
        # Streaming/resumable builds write directly into persistent pack & stage directories
        pack_out_dir = final_parent / safe_name
        stage_dir = Path(work_parent) / f"win3x-stage-{safe_name}"
        move_after = False
        cleanup_work = False
    else:
        work_dir = Path(tempfile.mkdtemp(prefix="win3x-pack-", dir=work_parent))
        pack_out_dir = work_dir / "pack"
        stage_dir = work_dir / "stage"
        move_after = True
        cleanup_work = True

    print("=== mister-pack eXoWin3x build ===", flush=True)
    print("  name:       ", recipe.name, flush=True)
    print("  collection: ", exo_root, flush=True)
    print("  output:     ", final_parent, flush=True)
    print("  dos71_base: ", dos71_base, flush=True)
    print("  games:      ", len(selected), flush=True)
    print("  preview:    ", recipe.readme_preview_style if recipe.generate_readme_ans else "disabled", flush=True)
    print("  fullscreen: ", recipe.fullscreen_ansi, f"(overlay {recipe.overlay_delay:g}s)", flush=True)
    if streaming_mb > 0:
        print("  streaming:  ", f"{streaming_mb} MB FAT32 VHD (resume={resume})", flush=True)
    elif staged_on_local_ssd:
        print("  staging:    ", stage_dir, "(local SSD for speed & VHD locking)", flush=True)

    t0 = time.time()
    try:
        vhd_path = wpb.build_pack(
            selected,
            safe_name,
            pack_out_dir,
            stage_dir,
            generate_ansi=recipe.generate_readme_ans,
            resume=resume,
            stream_vhd_mb=streaming_mb,
            fullscreen_ansi=recipe.fullscreen_ansi,
            overlay_delay=recipe.overlay_delay,
            preview_style=recipe.readme_preview_style,
        )

        final_pack_dir = pack_out_dir
        final_vhd = vhd_path
        if move_after:
            dest = final_parent / safe_name
            idx = 2
            while dest.exists():
                dest = final_parent / f"{safe_name}-{idx}"
                idx += 1
            if staged_on_local_ssd:
                print(f"Copying finished pack to {dest}…", flush=True)
            shutil.move(str(pack_out_dir), str(dest))
            final_pack_dir = dest
            final_vhd = dest / vhd_path.name

        elapsed = (time.time() - t0) / 60.0
        print(f"=== done ok=True elapsed={elapsed:.1f} min ===", flush=True)
        print("  PACK_DIR:", final_pack_dir, flush=True)
        print("  VHD:", final_vhd, flush=True)
        return 0
    except Exception as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        import traceback

        traceback.print_exc()
        return 1
    finally:
        if cleanup_work:
            shutil.rmtree(pack_out_dir.parent, ignore_errors=True)

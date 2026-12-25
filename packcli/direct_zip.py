"""MiSTer Direct-ZIP SD Card Curator for untouched eXoDOS v6 & eXoWin3x archives.

Exports curated subsets of untouched `.zip` archives + their `!dos/<ShortDir>/dosbox.conf`
(or `!win3x/<ShortDir>/dosbox.conf`) metadata straight to a MiSTer SD card (or a
mirror-ready staging overlay) for `eXoDOS_20261224.rbf` / `eXoWin3x_20261224.rbf` +
`MiSTer_exo` — zero PC conversion, zero `Boot.img`, and zero disk tools required.
"""

from __future__ import annotations

import errno
import json
import os
import re
import shutil
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from packcli.config import converter_root
from packcli.recipe import PackRecipe

DOWNLOADER_SECTION = "flynnsbit/exodos"
DOWNLOADER_DB_URL = (
    "https://raw.githubusercontent.com/flynnsbit/z486_MiSTer/"
    "exodos-native/downloader/exodos.json.zip"
)
PROTECTED_ZIPS = frozenset({"exodos_base.zip", "exowin3x_base.zip"})
COPY_CHUNK_BYTES = 4 * 1024 * 1024  # 4 MiB streaming chunks


@dataclass
class ResolvedDirectZipGame:
    requested_title: str
    catalog_title: str
    short_dir: str
    zip_path: Path | None
    zip_size: int
    conf_path: Path | None
    conf_size: int


@dataclass
class DirectZipDestination:
    mode: str  # mister_sd_root | mister_games_dir | mister_z486_dir | staging_folder
    export_root: Path
    games_dir: Path
    conf_root: Path
    sd_root: Path | None


def _safe_pack_name(name: str, default: str = "MiSTer_DirectZIP") -> str:
    cleaned = re.sub(r'[/\\:?%*|"\'<>(),]', "_", name or "")
    squashed = "_".join(cleaned.split())
    return squashed or default


def _format_bytes(num_bytes: int) -> str:
    n = float(max(0, num_bytes))
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024.0 or unit == "TB":
            if unit in ("B", "KB"):
                return f"{int(round(n))} {unit}"
            return f"{n:.2f} {unit}"
        n /= 1024.0
    return f"{n:.2f} TB"


def _find_child_ci(parent: Path, target_lower: str) -> Path | None:
    if not parent.is_dir():
        return None
    try:
        for child in parent.iterdir():
            if child.name.lower() == target_lower:
                return child
    except OSError:
        direct = parent / target_lower
        if direct.exists():
            return direct
    return None


def resolve_collection_dirs(
    collection_dir: str | Path, collection_type: str
) -> tuple[Path, Path, Path, str]:
    """Return ``(exo_root, zips_dir, conf_root, conf_subdir_name)``."""
    col_type = (collection_type or "exodos").strip().lower()
    is_w3x = col_type in ("exowin3x", "win3x", "windows3x", "windows_3x", "windows 3x")
    conf_sub = "!win3x" if is_w3x else "!dos"
    raw = str(collection_dir or "").strip()
    if not raw:
        return Path(""), Path(""), Path(""), conf_sub

    p = Path(os.path.abspath(os.path.expanduser(raw)))
    if is_w3x:
        from packcli.win3x import resolve_win3x_dirs

        exo_root, zips_dir, conf_root = resolve_win3x_dirs(p)
        return exo_root, zips_dir, conf_root, conf_sub

    # Normalize eXoDOS root (accepts root, eXo/, or eXo/eXoDOS/)
    exo_root = p
    zips_dir = p / "eXo" / "eXoDOS"
    if (p / "!dos").is_dir() or (
        p.name.lower() == "exodos" and p.parent.name.lower() == "exo"
    ):
        zips_dir = p
        exo_root = p.parent.parent if p.parent.name.lower() == "exo" else p
    elif p.name.lower() == "exo":
        sub = _find_child_ci(p, "exodos")
        if sub and sub.is_dir():
            zips_dir = sub
            exo_root = p.parent
    else:
        exo_sub = _find_child_ci(p, "exo")
        if exo_sub and exo_sub.is_dir():
            gdir = _find_child_ci(exo_sub, "exodos")
            if gdir and gdir.is_dir():
                zips_dir = gdir
                exo_root = p

    conf_root = _find_child_ci(zips_dir, "!dos") or (zips_dir / "!dos")
    return exo_root, zips_dir, conf_root, conf_sub


def _is_mister_sd_root(path: Path) -> bool:
    """Return True if ``path`` looks like a MiSTer SD card / ``/media/fat`` root."""
    if not path.is_dir():
        return False
    marker_files = ("mister.ini", "downloader.ini", "mister", "mister_exo")
    marker_dirs = ("_computer", "_console", "scripts")
    try:
        names = {child.name.lower(): child for child in path.iterdir()}
    except OSError:
        return False
    if any(m in names and names[m].is_file() for m in marker_files):
        return True
    if any(m in names and names[m].is_dir() for m in marker_dirs):
        return True
    games = names.get("games")
    if games and games.is_dir():
        for core_sub in ("z486", "ao486", "exodos", "exowin3x"):
            if _find_child_ci(games, core_sub) is not None:
                return True
    return False


def resolve_direct_zip_destination(
    output_dir: str | Path,
    collection_type: str,
    pack_name: str = "",
) -> DirectZipDestination:
    """Resolve where Direct-ZIP files & configs should land for ``output_dir``."""
    is_w3x = (collection_type or "exodos").strip().lower() in (
        "exowin3x",
        "win3x",
        "windows3x",
        "windows_3x",
        "windows 3x",
    )
    sub_name = "eXoWin3x" if is_w3x else "eXoDOS"
    conf_sub = "!win3x" if is_w3x else "!dos"
    out = Path(os.path.abspath(os.path.expanduser(str(output_dir))))
    low_name = out.name.lower()

    # 1. Direct MiSTer SD root (/Volumes/MISTER, E:\, /media/fat)
    if _is_mister_sd_root(out):
        games_dir = out / "games" / "Z486" / sub_name
        return DirectZipDestination(
            mode="mister_sd_root",
            export_root=out,
            games_dir=games_dir,
            conf_root=games_dir / conf_sub,
            sd_root=out,
        )

    # 2. User picked <SD>/games (or NAS /Volumes/_Roms/games)
    if low_name == "games" and (
        _is_mister_sd_root(out.parent)
        or _find_child_ci(out, "z486") is not None
        or _find_child_ci(out, "ao486") is not None
    ):
        sd_root = out.parent if _is_mister_sd_root(out.parent) else None
        games_dir = out / "Z486" / sub_name
        return DirectZipDestination(
            mode="mister_games_dir",
            export_root=out,
            games_dir=games_dir,
            conf_root=games_dir / conf_sub,
            sd_root=sd_root,
        )

    # 3. User picked <SD>/games/Z486
    if low_name == "z486":
        sd_root = (
            out.parent.parent
            if out.parent.name.lower() == "games" and _is_mister_sd_root(out.parent.parent)
            else None
        )
        games_dir = out / sub_name
        return DirectZipDestination(
            mode="mister_z486_dir",
            export_root=out,
            games_dir=games_dir,
            conf_root=games_dir / conf_sub,
            sd_root=sd_root,
        )

    # 4. User picked <SD>/games/Z486/eXoDOS or eXoWin3x directly
    if low_name in ("exodos", "exowin3x") and out.parent.name.lower() in ("z486", "games"):
        sd_root = None
        if out.parent.name.lower() == "z486" and out.parent.parent.name.lower() == "games":
            if _is_mister_sd_root(out.parent.parent.parent):
                sd_root = out.parent.parent.parent
        elif out.parent.name.lower() == "games" and _is_mister_sd_root(out.parent.parent):
            sd_root = out.parent.parent
        return DirectZipDestination(
            mode="mister_z486_dir",
            export_root=out,
            games_dir=out,
            conf_root=out / conf_sub,
            sd_root=sd_root,
        )

    # 5. Normal staging directory on PC/Mac: mirror-ready SD card overlay
    safe = _safe_pack_name(
        pack_name,
        default="eXoWin3x_DirectZIP" if is_w3x else "eXoDOS_DirectZIP",
    )
    export_root = out / "direct_zip" / safe
    games_dir = export_root / "games" / "Z486" / sub_name
    return DirectZipDestination(
        mode="staging_folder",
        export_root=export_root,
        games_dir=games_dir,
        conf_root=games_dir / conf_sub,
        sd_root=None,
    )


def _load_csv_catalog(collection_type: str, conv_root: Path) -> tuple[dict[str, tuple[str, str]], dict[str, tuple[str, str]]]:
    """Load bundled CSV returning ``(by_title_lower, by_short_lower)`` -> ``(title, short_dir)``."""
    is_w3x = (collection_type or "exodos").strip().lower() in (
        "exowin3x",
        "win3x",
        "windows3x",
        "windows_3x",
        "windows 3x",
    )
    csv_path = conv_root / "data" / ("eXoWin3xv2.csv" if is_w3x else "eXoDOSv6.csv")
    by_title: dict[str, tuple[str, str]] = {}
    by_short: dict[str, tuple[str, str]] = {}
    if not csv_path.is_file():
        return by_title, by_short
    for raw in csv_path.read_text(encoding="utf-8", errors="ignore").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or ";" not in line:
            continue
        title, short_dir = line.split(";", 1)
        title = title.strip()
        short_dir = short_dir.strip()
        if not title or not short_dir:
            continue
        by_title[title.lower()] = (title, short_dir)
        by_short[short_dir.lower()] = (title, short_dir)
    return by_title, by_short


def resolve_selected_games(
    games: list[str],
    collection_dir: str | Path,
    collection_type: str,
    conv_root: Path | None = None,
) -> tuple[list[ResolvedDirectZipGame], Path, Path]:
    """Resolve requested game titles against actual `.zip` files and `!dos`/`!win3x` configs."""
    conv = conv_root or converter_root()
    _, zips_dir, conf_root, _ = resolve_collection_dirs(collection_dir, collection_type)
    by_title, by_short = _load_csv_catalog(collection_type, conv)

    # Index actual .zip archives in zips_dir (case-insensitive stem -> Path)
    disk_zips: dict[str, Path] = {}
    if zips_dir.is_dir():
        try:
            for entry in zips_dir.iterdir():
                if entry.is_file() and entry.suffix.lower() == ".zip":
                    if entry.name.lower() in PROTECTED_ZIPS:
                        continue
                    disk_zips[entry.stem.lower()] = entry
        except OSError:
            pass

    # Index !dos / !win3x subdirectories (case-insensitive dir name -> Path)
    conf_dirs: dict[str, Path] = {}
    if conf_root.is_dir():
        try:
            for entry in conf_root.iterdir():
                if entry.is_dir():
                    conf_dirs[entry.name.lower()] = entry
        except OSError:
            pass

    # Clean-title fallback index (strips trailing "(YYYY)")
    by_clean: dict[str, tuple[str, str]] = {}
    for _, pair in by_title.items():
        clean = re.sub(r"\s*\(\d{4}\)\s*$", "", pair[0]).strip().lower()
        if clean and clean not in by_clean:
            by_clean[clean] = pair

    resolved: list[ResolvedDirectZipGame] = []
    seen_req: set[str] = set()

    for raw_req in games:
        req = str(raw_req or "").strip()
        if not req:
            continue
        req_low = req.lower()
        if req_low in seen_req:
            continue
        seen_req.add(req_low)

        clean_req = re.sub(r"\s*\(\d{4}\)\s*$", "", req_low).strip()
        cat_hit = by_title.get(req_low) or by_short.get(req_low) or by_clean.get(clean_req)
        catalog_title = cat_hit[0] if cat_hit else req
        short_dir = cat_hit[1] if cat_hit else ""

        # Locate real .zip file on disk
        zip_path: Path | None = (
            disk_zips.get(catalog_title.lower())
            or disk_zips.get(req_low)
        )
        # Fallback: inspect !dos/<short_dir>/*.bat to discover exact zip stem
        conf_dir_path = conf_dirs.get(short_dir.lower()) if short_dir else None
        if zip_path is None and conf_dir_path and conf_dir_path.is_dir():
            try:
                for bf in conf_dir_path.iterdir():
                    if bf.is_file() and bf.suffix.lower() == ".bat":
                        low_stem = bf.stem.lower()
                        if low_stem in ("install", "exception", "altlauncher"):
                            continue
                        if low_stem in disk_zips:
                            zip_path = disk_zips[low_stem]
                            break
            except OSError:
                pass
        # Last-resort fallback: sanitized filename characters (: -> _, / -> _, etc.)
        if zip_path is None:
            sanitized = re.sub(r'[:?*/\\<>|"]', "_", catalog_title).lower()
            zip_path = disk_zips.get(sanitized)

        # Locate dosbox.conf
        conf_path: Path | None = None
        if conf_dir_path and conf_dir_path.is_dir():
            cand = _find_child_ci(conf_dir_path, "dosbox.conf")
            if cand and cand.is_file():
                conf_path = cand
            # Preserve exact casing of short_dir from disk
            short_dir = conf_dir_path.name

        zip_size = 0
        if zip_path is not None:
            try:
                zip_size = zip_path.stat().st_size
            except OSError:
                zip_size = 0

        conf_size = 0
        if conf_path is not None:
            try:
                conf_size = conf_path.stat().st_size
            except OSError:
                conf_size = 0

        resolved.append(
            ResolvedDirectZipGame(
                requested_title=req,
                catalog_title=catalog_title,
                short_dir=short_dir,
                zip_path=zip_path,
                zip_size=zip_size,
                conf_path=conf_path,
                conf_size=conf_size,
            )
        )

    return resolved, zips_dir, conf_root


def _free_space_for_path(target: Path) -> int | None:
    cur = target
    for _ in range(16):
        if cur.exists():
            try:
                return int(shutil.disk_usage(cur).free)
            except OSError:
                return None
        if cur.parent == cur:
            break
        cur = cur.parent
    return None


def estimate_direct_zip(
    games: list[str],
    collection_dir: str | Path,
    collection_type: str = "exodos",
    output_dir: str | Path = "",
    pack_name: str = "",
    cache_gb: int = 32,
    conv_root: Path | None = None,
) -> dict[str, Any]:
    """Compute exact ZIP sizes, already-present counts, and destination free space."""
    cache_gb = max(4, int(cache_gb or 32))
    resolved, zips_dir, _ = resolve_selected_games(
        games, collection_dir, collection_type, conv_root
    )
    dest = (
        resolve_direct_zip_destination(output_dir, collection_type, pack_name)
        if str(output_dir or "").strip()
        else None
    )

    matched = [g for g in resolved if g.zip_path is not None]
    missing = [g for g in resolved if g.zip_path is None]

    total_zip_bytes = sum(g.zip_size for g in matched)
    total_conf_bytes = sum(g.conf_size for g in matched)
    conf_found_count = sum(1 for g in matched if g.conf_path is not None)
    oversized_fat32_count = sum(1 for g in matched if g.zip_size >= (4 * 1024**3 - 1))

    already_present_count = 0
    already_present_bytes = 0
    if dest is not None and dest.games_dir.is_dir():
        for g in matched:
            assert g.zip_path is not None
            existing = dest.games_dir / g.zip_path.name
            try:
                if existing.is_file() and existing.stat().st_size == g.zip_size:
                    already_present_count += 1
                    already_present_bytes += g.zip_size
            except OSError:
                pass

    bytes_to_copy = max(0, total_zip_bytes - already_present_bytes) + total_conf_bytes
    cache_bytes = cache_gb * (1024**3)
    recommended_total_bytes = total_zip_bytes + total_conf_bytes + cache_bytes

    dest_free_bytes = (
        _free_space_for_path(dest.games_dir) if dest is not None else None
    )
    fits_copy = (
        True if dest_free_bytes is None else (dest_free_bytes >= bytes_to_copy)
    )
    fits_with_cache = (
        True
        if dest_free_bytes is None
        else (dest_free_bytes >= bytes_to_copy + cache_bytes)
    )

    return {
        "collection_type": collection_type,
        "zips_dir": str(zips_dir),
        "zips_dir_exists": zips_dir.is_dir(),
        "requested_count": len(resolved),
        "matched_count": len(matched),
        "missing_count": len(missing),
        "missing_titles": [g.requested_title for g in missing[:10]],
        "conf_found_count": conf_found_count,
        "oversized_fat32_count": oversized_fat32_count,
        "total_zip_bytes": total_zip_bytes,
        "total_conf_bytes": total_conf_bytes,
        "already_present_count": already_present_count,
        "already_present_bytes": already_present_bytes,
        "bytes_to_copy": bytes_to_copy,
        "cache_gb": cache_gb,
        "cache_bytes": cache_bytes,
        "recommended_total_bytes": recommended_total_bytes,
        "dest_mode": dest.mode if dest else "staging_folder",
        "dest_export_root": str(dest.export_root) if dest else "",
        "dest_games_dir": str(dest.games_dir) if dest else "",
        "dest_sd_root": str(dest.sd_root) if (dest and dest.sd_root) else "",
        "dest_free_bytes": dest_free_bytes,
        "fits_copy": fits_copy,
        "fits_with_cache": fits_with_cache,
    }


def render_downloader_snippet() -> str:
    return (
        f"[{DOWNLOADER_SECTION}]\n"
        f"db_url = {DOWNLOADER_DB_URL}\n"
    )


def render_mister_ini_snippet(cache_gb: int = 32) -> str:
    gb = max(4, int(cache_gb or 32))
    blocks = []
    for section in ("eXoDOS", "eXoWin3x", "Z486"):
        blocks.append(
            f"[{section}]\n"
            f"main=MiSTer_exo\n"
            f"exodos_cache_gb={gb}\n"
            f"exodos_cache_dir=cache/exodos\n"
            f"exowin_cache_gb={gb}\n"
            f"exowin_cache_dir=cache/exowin3x\n"
        )
    return "\n".join(blocks)


def _extract_ini_sections(text: str) -> set[str]:
    sections: set[str] = set()
    for line in text.splitlines():
        m = re.match(r"^\s*\[([^\]]+)\]\s*$", line)
        if m:
            sections.add(m.group(1).strip().lower())
    return sections


def _backup_ini_once(path: Path) -> Path:
    bak = path.with_name(path.name + ".bak")
    if not bak.exists():
        shutil.copy2(path, bak)
        return bak
    alt = path.with_name(path.name + ".exodos-toolkit.bak")
    shutil.copy2(path, alt)
    return alt


def _append_ini_text(path: Path, block: str) -> None:
    if path.is_file():
        raw = path.read_bytes()
        eol = "\r\n" if b"\r\n" in raw else "\n"
        existing = raw.decode("utf-8", errors="replace")
        norm_block = block.replace("\r\n", "\n").replace("\n", eol)
        sep = "" if existing.endswith(eol + eol) else (eol if existing.endswith(eol) else eol + eol)
        path.write_bytes((existing + sep + norm_block).encode("utf-8"))
    else:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(block, encoding="utf-8")


def apply_mister_ini_config(sd_root: Path, cache_gb: int = 32) -> dict[str, Any]:
    """Safely add `[flynnsbit/exodos]` to downloader.ini and core sections to MiSTer.ini."""
    gb = max(4, int(cache_gb or 32))
    summary: dict[str, Any] = {
        "sd_root": str(sd_root),
        "downloader_ini": "unchanged",
        "mister_ini": "unchanged",
        "backups": [],
    }

    # 1. downloader.ini
    dl_path = _find_child_ci(sd_root, "downloader.ini") or (sd_root / "downloader.ini")
    if dl_path.is_file():
        text = dl_path.read_text(encoding="utf-8", errors="ignore")
        if DOWNLOADER_SECTION.lower() not in _extract_ini_sections(text):
            bak = _backup_ini_once(dl_path)
            summary["backups"].append(str(bak))
            _append_ini_text(dl_path, render_downloader_snippet())
            summary["downloader_ini"] = f"updated ({dl_path.name})"
        else:
            summary["downloader_ini"] = "already configured"
    else:
        _append_ini_text(dl_path, render_downloader_snippet())
        summary["downloader_ini"] = f"created ({dl_path.name})"

    # 2. MiSTer.ini
    mi_path = _find_child_ci(sd_root, "mister.ini") or (sd_root / "MiSTer.ini")
    existing_sections: set[str] = set()
    if mi_path.is_file():
        existing_sections = _extract_ini_sections(
            mi_path.read_text(encoding="utf-8", errors="ignore")
        )

    missing_blocks: list[str] = []
    for section in ("eXoDOS", "eXoWin3x", "Z486"):
        if section.lower() not in existing_sections:
            missing_blocks.append(
                f"[{section}]\n"
                f"main=MiSTer_exo\n"
                f"exodos_cache_gb={gb}\n"
                f"exodos_cache_dir=cache/exodos\n"
                f"exowin_cache_gb={gb}\n"
                f"exowin_cache_dir=cache/exowin3x\n"
            )

    if missing_blocks:
        if mi_path.is_file():
            bak = _backup_ini_once(mi_path)
            summary["backups"].append(str(bak))
            _append_ini_text(mi_path, "\n".join(missing_blocks))
            summary["mister_ini"] = f"updated ({mi_path.name})"
        else:
            _append_ini_text(mi_path, "\n".join(missing_blocks))
            summary["mister_ini"] = f"created ({mi_path.name})"
    else:
        summary["mister_ini"] = "already configured"

    return summary


def _render_readme(
    collection_type: str,
    dest: DirectZipDestination,
    exported_count: int,
    conf_count: int,
    total_zip_bytes: int,
    cache_gb: int,
    ini_result: dict[str, Any] | None,
) -> str:
    is_w3x = collection_type == "exowin3x"
    label = "eXoWin3x (Windows 3.1)" if is_w3x else "eXoDOS v6 (MS-DOS)"
    core_name = "eXoWin3x" if is_w3x else "eXoDOS"
    sub_name = "eXoWin3x" if is_w3x else "eXoDOS"
    conf_sub = "!win3x" if is_w3x else "!dos"

    lines = [
        f"MiSTer FPGA Direct-ZIP Curated SD Export — {label}",
        "=" * 64,
        "",
        f"Exported games: {exported_count} untouched .zip archives ({_format_bytes(total_zip_bytes)})",
        f"Companion configs: {conf_count} {conf_sub}/<Game>/dosbox.conf files",
        f"MiSTer cache budget: {cache_gb} GB (LRU auto-managed in /media/fat/cache/)",
        "",
    ]

    if dest.mode == "staging_folder":
        lines.extend([
            "HOW TO INSTALL ON YOUR MISTER SD CARD",
            "-------------------------------------",
            f"1. Copy the `games/` folder from this directory onto the root of your MiSTer SD card",
            f"   (so your archives live under `/media/fat/games/Z486/{sub_name}/`).",
            "   Tip: Use exFAT on your MiSTer SD card if any game .zip is larger than 4 GB.",
            "",
            "2. Append `downloader_exodos_snippet.ini` to `/media/fat/downloader.ini`:",
            "",
            render_downloader_snippet().rstrip(),
            "",
            "3. Append `MiSTer_exodos_snippet.ini` to `/media/fat/MiSTer.ini`:",
            "",
            render_mister_ini_snippet(cache_gb).rstrip(),
            "",
        ])
    else:
        lines.extend([
            "INSTALLED DIRECTLY TO MISTER SD LAYOUT",
            "--------------------------------------",
            f"Games location: {dest.games_dir}",
        ])
        if ini_result:
            lines.extend([
                f"downloader.ini: {ini_result.get('downloader_ini')}",
                f"MiSTer.ini:     {ini_result.get('mister_ini')}",
            ])
            if ini_result.get("backups"):
                lines.append(f"Backups saved:  {', '.join(ini_result['backups'])}")
        lines.append("")

    lines.extend([
        "FIRST-TIME LAUNCH ON MISTER FPGA",
        "--------------------------------",
        "1. Boot your MiSTer and run `Scripts -> downloader` (or `update_all`) ONCE.",
        "   This installs `eXoDOS_20261224.rbf`, `eXoWin3x_20261224.rbf`, `MiSTer_exo`,",
        "   `exodos_base.zip`, `exowin3x_base.zip`, and the S3 / ET4000AX VGA BIOS ROMs.",
        f"2. Launch `Computer -> {core_name}`.",
        "3. Open the OSD (F12) -> `IDE 0-0` -> browse into `Z486/{0}/` -> pick any `.zip`!".format(sub_name),
        "4. First launch extracts an isolated persistent `c.vhd` (preserving saves/configs)",
        "   into `/media/fat/cache/`; subsequent launches are instant!",
        "5. Multi-CD games: press `Ctrl+F4` anytime during play to lazily extract & swap discs.",
        "",
        "More info: https://github.com/flynnsbit/z486_MiSTer",
        "",
    ])
    return "\n".join(lines)


def _atomic_copy_file(src: Path, dst: Path) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    part = dst.with_name(dst.name + ".part")
    try:
        with open(src, "rb") as fin, open(part, "wb") as fout:
            while True:
                buf = fin.read(COPY_CHUNK_BYTES)
                if not buf:
                    break
                fout.write(buf)
        try:
            st = src.stat()
            os.utime(part, (st.st_atime, st.st_mtime))
        except OSError:
            pass
        os.replace(part, dst)
    except BaseException:
        try:
            if part.exists():
                part.unlink()
        except OSError:
            pass
        raise


def export_direct_zip_from_recipe(recipe: PackRecipe) -> int:
    """Execute a MiSTer Direct-ZIP SD card export from a resolved PackRecipe."""
    recipe = recipe.resolved()
    col_type = recipe.collection_type
    is_w3x = col_type == "exowin3x"
    cache_gb = max(4, int(recipe.direct_zip_cache_gb or 32))
    configure_ini = bool(recipe.direct_zip_configure_ini)
    skip_existing = bool(recipe.direct_zip_skip_existing)
    prune = bool(recipe.direct_zip_prune)

    exo_root, zips_dir, _, conf_sub = resolve_collection_dirs(recipe.collection, col_type)
    if not recipe.collection or not zips_dir.is_dir():
        expected = "eXo/eXoWin3x" if is_w3x else "eXo/eXoDOS"
        print(
            f"ERROR: collection folder not found (expected {expected} under '{recipe.collection}')",
            file=sys.stderr,
        )
        return 1
    if not recipe.games:
        print("ERROR: recipe has no games selected", file=sys.stderr)
        return 1

    resolved, _, _ = resolve_selected_games(recipe.games, exo_root, col_type)
    matched = [g for g in resolved if g.zip_path is not None]
    missing = [g for g in resolved if g.zip_path is None]

    if not matched:
        sample = ", ".join(g.requested_title for g in missing[:5])
        print(
            f"ERROR: none of the {len(resolved)} selected game .zip archives were found in {zips_dir} ({sample})",
            file=sys.stderr,
        )
        return 1

    dest = resolve_direct_zip_destination(recipe.output, col_type, recipe.name)
    total_zip_bytes = sum(g.zip_size for g in matched)

    print("=== mister-pack Direct-ZIP SD export ===", flush=True)
    print("  collection: ", exo_root, f"({col_type})", flush=True)
    print("  dest_mode:  ", dest.mode, flush=True)
    print("  games_dir:  ", dest.games_dir, flush=True)
    if dest.sd_root:
        print("  sd_root:    ", dest.sd_root, flush=True)
    print("  games:      ", f"{len(matched)} matched" + (f", {len(missing)} missing" if missing else ""), flush=True)
    print("  total_size: ", _format_bytes(total_zip_bytes), f"(cache budget: {cache_gb} GB)", flush=True)
    print("  options:    ", f"skip_existing={skip_existing}, configure_ini={configure_ini}, prune={prune}", flush=True)

    if missing:
        print(
            f"  <WARNING> {len(missing)} selected game(s) have no .zip on disk (Lite set?): "
            + ", ".join(g.requested_title for g in missing[:5])
            + ("…" if len(missing) > 5 else ""),
            flush=True,
        )

    # Pre-check available disk space before starting large copies
    bytes_needed = 0
    for g in matched:
        assert g.zip_path is not None
        dst_zip = dest.games_dir / g.zip_path.name
        if skip_existing and dst_zip.is_file():
            try:
                if dst_zip.stat().st_size == g.zip_size:
                    continue
            except OSError:
                pass
        bytes_needed += g.zip_size + g.conf_size

    free_bytes = _free_space_for_path(dest.games_dir)
    if free_bytes is not None and bytes_needed > free_bytes:
        print(
            f"ERROR: Not enough free space at {dest.games_dir} — need {_format_bytes(bytes_needed)}, "
            f"only {_format_bytes(free_bytes)} available.",
            file=sys.stderr,
        )
        return 1

    dest.games_dir.mkdir(parents=True, exist_ok=True)
    dest.conf_root.mkdir(parents=True, exist_ok=True)

    t0 = time.time()
    copied_zips = 0
    reused_zips = 0
    copied_bytes = 0
    conf_copied = 0
    kept_zip_names: set[str] = set()
    manifest_games: list[dict[str, Any]] = []

    total = len(matched)
    for idx, item in enumerate(matched, 1):
        assert item.zip_path is not None
        dst_zip = dest.games_dir / item.zip_path.name
        kept_zip_names.add(item.zip_path.name.lower())

        already_ok = False
        if skip_existing and dst_zip.is_file():
            try:
                if dst_zip.stat().st_size == item.zip_size:
                    already_ok = True
            except OSError:
                already_ok = False

        if already_ok:
            reused_zips += 1
            print(
                f"[{idx}/{total}] Reusing {item.zip_path.name} ({_format_bytes(item.zip_size)})",
                flush=True,
            )
        else:
            print(
                f"[{idx}/{total}] Copying {item.zip_path.name} ({_format_bytes(item.zip_size)})…",
                flush=True,
            )
            try:
                _atomic_copy_file(item.zip_path, dst_zip)
            except OSError as exc:
                if exc.errno == errno.EFBIG:
                    print(
                        f"ERROR: {item.zip_path.name} ({_format_bytes(item.zip_size)}) exceeds the 4 GB FAT32 file size limit. Format your MiSTer SD card as exFAT.",
                        file=sys.stderr,
                    )
                    return 1
                if exc.errno == errno.ENOSPC:
                    print(
                        f"ERROR: Destination drive ran out of space while copying {item.zip_path.name}.",
                        file=sys.stderr,
                    )
                    return 1
                print(f"ERROR: Failed to copy {item.zip_path.name}: {exc}", file=sys.stderr)
                return 1
            copied_zips += 1
            copied_bytes += item.zip_size

        has_conf = False
        if item.conf_path is not None and item.short_dir:
            dst_conf = dest.conf_root / item.short_dir / item.conf_path.name
            need_conf = True
            if skip_existing and dst_conf.is_file():
                try:
                    if dst_conf.stat().st_size == item.conf_size:
                        need_conf = False
                except OSError:
                    need_conf = True
            if need_conf:
                _atomic_copy_file(item.conf_path, dst_conf)
            conf_copied += 1
            has_conf = True

        manifest_games.append({
            "title": item.catalog_title,
            "short_dir": item.short_dir,
            "zip_name": item.zip_path.name,
            "zip_bytes": item.zip_size,
            "has_dosbox_conf": has_conf,
        })

    # Optional mirror prune (never removes base container ZIPs or ROMs)
    pruned_count = 0
    pruned_bytes = 0
    if prune and dest.games_dir.is_dir():
        for entry in sorted(dest.games_dir.iterdir()):
            if not entry.is_file() or entry.suffix.lower() != ".zip":
                continue
            low = entry.name.lower()
            if low in kept_zip_names or low in PROTECTED_ZIPS:
                continue
            try:
                sz = entry.stat().st_size
                entry.unlink()
                pruned_count += 1
                pruned_bytes += sz
                print(f"  Pruned unselected archive: {entry.name} ({_format_bytes(sz)})", flush=True)
            except OSError as exc:
                print(f"  <WARNING> Could not remove {entry.name}: {exc}", flush=True)

    # Write MiSTer configs or ready-to-paste snippets
    ini_result: dict[str, Any] | None = None
    if dest.sd_root is not None and configure_ini:
        print("Updating MiSTer downloader.ini & MiSTer.ini (with .bak backups)…", flush=True)
        ini_result = apply_mister_ini_config(dest.sd_root, cache_gb=cache_gb)
        print(f"  downloader.ini: {ini_result['downloader_ini']}", flush=True)
        print(f"  MiSTer.ini:     {ini_result['mister_ini']}", flush=True)
    else:
        snippet_dir = dest.export_root if dest.mode == "staging_folder" else dest.games_dir
        (snippet_dir / "downloader_exodos_snippet.ini").write_text(
            render_downloader_snippet(), encoding="utf-8"
        )
        (snippet_dir / "MiSTer_exodos_snippet.ini").write_text(
            render_mister_ini_snippet(cache_gb), encoding="utf-8"
        )

    doc_dir = dest.export_root if dest.mode == "staging_folder" else dest.games_dir
    (doc_dir / "README_MISTER_DIRECT_ZIP.txt").write_text(
        _render_readme(
            col_type,
            dest,
            exported_count=total,
            conf_count=conf_copied,
            total_zip_bytes=total_zip_bytes,
            cache_gb=cache_gb,
            ini_result=ini_result,
        ),
        encoding="utf-8",
    )
    manifest = {
        "format": "mister_direct_zip",
        "collection_type": col_type,
        "pack_name": recipe.name,
        "dest_mode": dest.mode,
        "games_dir": str(dest.games_dir),
        "cache_gb": cache_gb,
        "exported_count": total,
        "copied_count": copied_zips,
        "reused_count": reused_zips,
        "missing_count": len(missing),
        "conf_count": conf_copied,
        "total_zip_bytes": total_zip_bytes,
        "pruned_count": pruned_count,
        "ini_result": ini_result,
        "games": manifest_games,
    }
    (doc_dir / "direct_zip_manifest.json").write_text(
        json.dumps(manifest, indent=2) + "\n", encoding="utf-8"
    )

    elapsed_s = time.time() - t0
    print(
        f"=== Direct-ZIP export complete in {elapsed_s:.1f}s "
        f"({copied_zips} copied, {reused_zips} reused, {conf_copied} {conf_sub} configs, "
        f"{_format_bytes(total_zip_bytes)} total"
        + (f", {pruned_count} pruned [{_format_bytes(pruned_bytes)} freed]" if pruned_count else "")
        + ") ===",
        flush=True,
    )
    print(f"  PACK_DIR: {dest.export_root}", flush=True)
    print(f"  DIRECT_ZIP_DIR: {dest.games_dir}", flush=True)
    return 0


def run_direct_zip_estimate(
    collection: str,
    collection_type: str = "exodos",
    output: str = "",
    pack_name: str = "",
    cache_gb: int = 32,
    games_file: str = "",
) -> int:
    games: list[str] = []
    if games_file:
        text = Path(games_file).read_text(encoding="utf-8", errors="ignore")
        games = [ln.strip() for ln in text.splitlines() if ln.strip()]
    elif not sys.stdin.isatty():
        text = sys.stdin.read()
        games = [ln.strip() for ln in text.splitlines() if ln.strip()]

    res = estimate_direct_zip(
        games=games,
        collection_dir=collection,
        collection_type=collection_type,
        output_dir=output,
        pack_name=pack_name,
        cache_gb=cache_gb,
    )
    print(json.dumps(res))
    return 0


def run_direct_zip_apply_ini(sd_root: str, cache_gb: int = 32) -> int:
    root = Path(os.path.abspath(os.path.expanduser(sd_root)))
    if not root.is_dir():
        print(f"ERROR: SD root folder not found: {root}", file=sys.stderr)
        return 1
    res = apply_mister_ini_config(root, cache_gb=cache_gb)
    print(json.dumps(res))
    return 0

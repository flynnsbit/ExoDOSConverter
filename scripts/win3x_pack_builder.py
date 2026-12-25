#!/usr/bin/env python3
"""Build a MiSTer z486 / AO486 eXoWin3x multi-game pack VHD + external CD media.

Architecture:
- FAT32 MS-DOS 7.1 with 3-byte W3XSTART IO.SYS patch (boots Windows 3.1 WIN /3)
- Unified C:\\WINDOWS\\ (S3VSND.DRV + VDDS3VSN.386 + SB16 + Win32s + WinG + VFW + QT + merged game DLLs)
- Bonus VBESVGA.DRV + VDDVBE.386 installed alongside S3 so C:\\SETVIDEO.BAT S3|VBE toggles cleanly
  (default on VHD and QEMU sandbox is native S3 Vision864 S3VSND.DRV + fastmmio=on)
- Pure 8.3 game data in C:\\W3X\\<SHORTDIR>\\ (zero 16-bit Win3.1 LFN issues)
- MyMenu entries in C:\\GAMES\\<Display Title (Year)>\\ (1_Start.bat, AUTORUN.BAT, README.ANS, README2.ANS)
- External CD images in <pack_dir>/cd/<shortdir>/ mounted via MiSTer IMGSET (CALL imgtry ide10 D ...)
"""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import os
import re
import shlex
import shutil
import struct
import subprocess
import sys
import unicodedata
import zipfile
from pathlib import Path
from typing import Any

CONVERTER_ROOT = Path(__file__).resolve().parent.parent
SCRATCH = Path(os.environ.get("EXOWIN3X_WORK_DIR") or (Path.home() / ".exodos-toolkit" / "win3x_work"))
DOS71_BASE = Path(os.environ.get("EXOWIN3X_DOS71_BASE") or (SCRATCH / "dos71_base"))
VBESVGA_DIR = Path(os.environ.get("EXOWIN3X_VBESVGA_DIR") or (CONVERTER_ROOT / "data" / "mister" / "vbesvga"))
EXO_ROOT = Path(os.environ.get("EXOWIN3X_COLLECTION") or "/Volumes/_eXo/eXoWin3x")
ZIPS_DIR = EXO_ROOT / "eXo" / "eXoWin3x"
CONF_ROOT = EXO_ROOT / "eXo" / "eXoWin3x" / "!win3x"
DOSASSETS_DIR: Path | None = None


def _find_mtool(name: str) -> str:
    """Resolve an mtools binary dynamically on macOS, Linux, or Windows."""
    hit = shutil.which(name)
    if hit:
        return hit
    for d in (
        Path("/opt/homebrew/bin"),
        Path("/usr/local/bin"),
        Path.home() / ".exodos-toolkit" / "prefix" / "bin",
        Path.home() / ".exodos-toolkit" / "bin",
    ):
        cand = d / (f"{name}.exe" if os.name == "nt" else name)
        if cand.is_file():
            return str(cand)
    return name


MFORMAT = _find_mtool("mformat")
MCOPY = _find_mtool("mcopy")
MMD = _find_mtool("mmd")
MATTRIB = _find_mtool("mattrib")


def _refresh_mtools() -> None:
    global MFORMAT, MCOPY, MMD, MATTRIB
    MFORMAT = _find_mtool("mformat")
    MCOPY = _find_mtool("mcopy")
    MMD = _find_mtool("mmd")
    MATTRIB = _find_mtool("mattrib")


def _resolve_win3x_subdirs(root: Path) -> tuple[Path, Path, Path]:
    """Normalize an eXoWin3x root (handles root, eXo/, or eXo/eXoWin3x/)."""
    p = root.expanduser()
    for sub_name in ("eXoWin3x", "eXoWin3X"):
        if (p / "eXo" / sub_name).is_dir():
            zdir = p / "eXo" / sub_name
            return p, zdir, zdir / "!win3x"
    if (p / "!win3x").is_dir():
        grand = p.parent.parent if p.parent.name.lower() == "exo" else p
        return grand, p, p / "!win3x"
    if p.name.lower() == "exo":
        for sub_name in ("eXoWin3x", "eXoWin3X"):
            if (p / sub_name).is_dir():
                zdir = p / sub_name
                return p.parent, zdir, zdir / "!win3x"
    zdir = p / "eXo" / "eXoWin3x"
    return p, zdir, zdir / "!win3x"


def configure_paths(
    *,
    collection: Path | str | None = None,
    dos_base: Path | str | None = None,
    vbesvga_dir: Path | str | None = None,
    dosassets: Path | str | None = None,
) -> None:
    """Configure runtime collection, DOS 7.1 base, and mtools paths portably."""
    global EXO_ROOT, ZIPS_DIR, CONF_ROOT, DOS71_BASE, VBESVGA_DIR, DOSASSETS_DIR
    _refresh_mtools()
    if collection:
        EXO_ROOT, ZIPS_DIR, CONF_ROOT = _resolve_win3x_subdirs(Path(collection))
    if dos_base:
        DOS71_BASE = Path(dos_base).expanduser()
    if vbesvga_dir:
        VBESVGA_DIR = Path(vbesvga_dir).expanduser()
    elif not VBESVGA_DIR.is_dir():
        for cand in (
            CONVERTER_ROOT / "data" / "mister" / "vbesvga",
            SCRATCH / "vbesvga",
            Path("/Users/flynnsbit/.gemini/antigravity/brain/a9907b87-91bb-428d-804d-1c1280cfb48a/scratch/exowin3x_work/vbesvga"),
        ):
            if cand.is_dir():
                VBESVGA_DIR = cand
                break
    if dosassets:
        DOSASSETS_DIR = Path(dosassets).expanduser()

SKIP_TOP_DIRS = frozenset({"windows", "sb16", "drivers"})
SKIP_ROOT_FILES = frozenset({
    "autoexec.bat", "config.sys", "runexit.exe", "choice.exe", "fakeshar.com",
    "command.com", "io.sys", "msdos.sys", "dosbox.conf",
})
MEDIA_EXTS = frozenset({".bin", ".cue", ".iso", ".img", ".ccd", ".sub", ".mds", ".mdf", ".chd"})
TEXT_REWRITE_EXTS = frozenset({".bat", ".ini", ".cfg", ".win", ".inf", ".txt", ".cnf", ".scr", ".arg", ".dsk"})
# Core Win3.1 multimedia runtime DLLs/DRVs where an older game-local copy (QT 1.1 / VfW 1.0)
# crashes with "Call to Undefined Dynalink" when paired with SYSTEM\'s QT 2.1.2 / VfW 1.1e MCI drivers.
STALE_LOCAL_MULTIMEDIA_DLLS = frozenset({
    "qtim.dll", "qtimcmgr.dll", "mciqtw.drv", "qtcvid.qtc", "qtraw.qtc",
    "qtrle.qtc", "qtrpza.qtc", "qtsmc.qtc", "qtrt21.qtc", "qtjpeg.qtc",
    "qcmc.qtc", "qtvhdw.dll", "msvideo.dll", "mciavi.drv", "mciole.dll",
    "msvidc.drv", "iccvid.drv",
})
# Backward-compatible shared redistributables in C:\WINDOWS\SYSTEM\ that MUST upgrade when a
# later title ships a newer/larger version (e.g. Jet 2.5 MSAJT200.DLL 1,063,680 vs Jet 2.0 995,136,
# CTL3DV2.DLL 26,832 vs 25,808, IR32.DLL 151,744 vs 151,552).
SYSTEM_REDIST_UPGRADE_ALLOW = frozenset({
    "system/msajt200.dll", "system/msajt112.dll", "system/vbdb300.dll",
    "system/ctl3dv2.dll", "system/ir32.dll",
    "system/ole2.dll", "system/ole2disp.dll", "system/ole2nls.dll",
    "system/ole2prox.dll", "system/storage.dll", "system/compobj.dll",
    "system/vbrun300.dll", "system/bwcc.dll", "system/threed.vbx",
    "system/cmdialog.vbx",
})
# Conflicting/rogue files that must never pollute C:\WINDOWS\SYSTEM\ or shadow SYSTEM\ from C:\WINDOWS\
WINDOWS_BLOCKED_MERGE_FILES = frozenset({
    "qtnotify.exe",
    "system/qtw.ini", "system/qtvrw32.qtc", "system/qtiv32.qtc",
    "system/qtmsvc.qtc", "system/qtyvu9.qtc", "system/fileio.dll",
    "system/vbesvga.drv", "system/vddvbe.386", "system/vbevmdib.3gr",
})
# Installer scratch/temp/uninstaller junk that must never bloat C:\WINDOWS\ root
# (16-bit apps like Director's getNthFileNameInFolder(GetWindowsDirectory()) scan C:\WINDOWS\ in O(N^2)!)
WINDOWS_ROOT_JUNK_EXTS = frozenset({
    ".tmp", "._mp", ".bak", ".b~k", ".bka", ".old", ".log", ".in~",
    ".~~~", ".isu", ".scr", ".wri", ".hlp", ".ico", ".bmp", ".wav", ".mid",
})
WINDOWS_ROOT_JUNK_EXES = frozenset({
    "unwise.exe", "uninst.exe", "unstall.exe", "unlink.exe", "uncandy.exe", "uncasino.exe",
    "uncsinst.exe", "unhotw.exe", "uninpil.exe", "untonk.exe", "untsac.exe", "untsasb.exe",
    "untsinst.exe", "uninst16.exe", "isun16.exe", "iun1401.exe", "iun1402.exe", "irunin31.exe",
    "irsetup.exe", "st4unst.exe", "myunin.exe", "lwuninst.exe", "hppunin.exe", "pptpunin.exe",
    "entclean.exe", "_instpgm.exe", "_setup.exe", "_msrstrt.exe", "setup1.exe", "setup132.exe",
    "setupmsk.exe", "setuptst.exe", "winsetup.exe", "mmsetup.exe", "bgsetup.exe", "edmkgrp.exe",
    "readme.exe", "qtnotify.exe", "_mssetup.bat", "tmpdelis.bat", "fiupd.bat",
})
SYSTEM_PROTECTED_ROOTS = frozenset({
    "windows", "dos", "drivers", "mymenu", "tmp", "temp", "sb16", "w3x", "games",
    "qemm", "picomem", "ultrasnd", "utils", "runexit.exe", "fakeshar.com", "command.com",
})


def make_83_dir(name: str, used: set[str]) -> str:
    clean = re.sub(r"[^A-Za-z0-9]", "", name).upper()[:8]
    if not clean:
        clean = "GAME"
    cand = clean
    idx = 1
    while cand in used:
        sfx = str(idx)
        cand = clean[: 8 - len(sfx)] + sfx
        idx += 1
    used.add(cand)
    return cand


def sanitize_display_dir(title: str, year: str) -> str:
    s = unicodedata.normalize("NFKD", title).encode("ascii", "ignore").decode("ascii")
    for ch in r'\/:*?"<>|':
        s = s.replace(ch, " -" if ch == ":" else "")
    s = re.sub(r"\s+", " ", s).strip(" .")
    if year and f"({year})" not in s:
        s = f"{s} ({year})"
    return s[:72].strip(" .")


WING_PRECALC_ENTRIES = [
    # S3VSND.DRV profiles for both Windows 3.1 FAT-date hashes (-5D92- pinned 2026-12-18 & -4126- DOSBox base)
    # Note: 8bpp uses (0,12), 16bpp RGB565 uses (2,12)...N, 24bpp uses (6,12)...N, 32bpp uses (12,12)...N!
    "S3VSND.DRV640x480x8(0,12)v3.10.0.61-5D92-1.0.0.37=ECHGECHGECHGECHGDDFFDDFFDDFFDDFFZZZZZZZZZZZZZZZZDDFFDDFGDDFFDDFF1F",
    "S3VSND.DRV800x600x8(0,12)v3.10.0.61-5D92-1.0.0.37=ECHGECHGECHGECHGDDFFDDFFDDFFDDFFZZZZZZZZZZZZZZZZDDFFDDFGDDFFDDFF1F",
    "S3VSND.DRV1024x768x8(0,12)v3.10.0.61-5D92-1.0.0.37=ECHGECHGECHGECHGDDFFDDFFDDFFDDFFZZZZZZZZZZZZZZZZDDFFDDFGDDFFDDFF1F",
    "S3VSND.DRV640x480x16(2,12)v3.10.0.61-5D92-1.0.0.37N=ZZICZZIHZZIHZZIHZZDGZZGGZZGGZZGGZZZZZZZZZZZZZZZZZZIHZZIHZZGGZZGH0F",
    "S3VSND.DRV800x600x16(2,12)v3.10.0.61-5D92-1.0.0.37N=ZZICZZIHZZIHZZIHZZDGZZGGZZGGZZGGZZZZZZZZZZZZZZZZZZIHZZIHZZGGZZGH0F",
    "S3VSND.DRV1024x768x16(2,12)v3.10.0.61-5D92-1.0.0.37N=ZZICZZIHZZIHZZIHZZDGZZGGZZGGZZGGZZZZZZZZZZZZZZZZZZIHZZIHZZGGZZGH0F",
    "S3VSND.DRV640x480x16(0,12)v3.10.0.61-5D92-1.0.0.37=ECHGECHGECHGECHGDDFFDDFFDDFFDDFFZZZZZZZZZZZZZZZZDDFFDDFGDDFFDDFF1F",
    "S3VSND.DRV800x600x16(0,12)v3.10.0.61-5D92-1.0.0.37=ECHGECHGECHGECHGDDFFDDFFDDFFDDFFZZZZZZZZZZZZZZZZDDFFDDFGDDFFDDFF1F",
    "S3VSND.DRV1024x768x16(0,12)v3.10.0.61-5D92-1.0.0.37=ECHGECHGECHGECHGDDFFDDFFDDFFDDFFZZZZZZZZZZZZZZZZDDFFDDFGDDFFDDFF1F",
    "S3VSND.DRV640x480x32(12,12)v3.10.0.61-5D92-1.0.0.37N=ZZIHZZIHZZIHZZIHZZGGZZGGZZGGZZGGZZZZZZZZZZZZZZZZZZIGZZIHZZGHZZGH0U",
    "S3VSND.DRV800x600x32(12,12)v3.10.0.61-5D92-1.0.0.37N=ZZIHZZIHZZIHZZIHZZGGZZGGZZGGZZGGZZZZZZZZZZZZZZZZZZIGZZIHZZGHZZGH0U",
    "S3VSND.DRV640x480x8(0,12)v3.10.0.61-4126-1.0.0.37=ECHGECHGECHGECHGDDFFDDFFDDFFDDFFZZZZZZZZZZZZZZZZDDFFDDFGDDFFDDFF1F",
    "S3VSND.DRV800x600x8(0,12)v3.10.0.61-4126-1.0.0.37=ECHGECHGECHGECHGDDFFDDFFDDFFDDFFZZZZZZZZZZZZZZZZDDFFDDFGDDFFDDFF1F",
    "S3VSND.DRV1024x768x8(0,12)v3.10.0.61-4126-1.0.0.37=ECHGECHGECHGECHGDDFFDDFFDDFFDDFFZZZZZZZZZZZZZZZZDDFFDDFGDDFFDDFF1F",
    "S3VSND.DRV640x480x16(2,12)v3.10.0.61-4126-1.0.0.37N=ZZICZZIHZZIHZZIHZZDGZZGGZZGGZZGGZZZZZZZZZZZZZZZZZZIHZZIHZZGGZZGH0F",
    "S3VSND.DRV800x600x16(2,12)v3.10.0.61-4126-1.0.0.37N=ZZICZZIHZZIHZZIHZZDGZZGGZZGGZZGGZZZZZZZZZZZZZZZZZZIHZZIHZZGGZZGH0F",
    "S3VSND.DRV640x480x32(12,12)v3.10.0.61-4126-1.0.0.37N=ZZIHZZIHZZIHZZIHZZGGZZGGZZGGZZGGZZZZZZZZZZZZZZZZZZIGZZIHZZGHZZGH0U",
    "VBESVGA.DRV640x480x8(0,12)v0.99.5.0-5D92-1.0.0.37=ECHGHGHGHGHGHGHGDDFFFFFFFFFFFFFFZZZZZZZZZZZZZZZZDDFFFFFFFFFFFFFF1H",
    "VBESVGA.DRV800x600x8(0,12)v0.99.5.0-5D92-1.0.0.37=ECHGHGHGHGHGHGHGDDFFFFFFFFFFFFFFZZZZZZZZZZZZZZZZDDFFFFFFFFFFFFFF1H",
    "VBESVGA.DRV1024x768x8(0,12)v0.99.5.0-5D92-1.0.0.37=ECHGHGHGHGHGHGHGDDFFFFFFFFFFFFFFZZZZZZZZZZZZZZZZDDFFFFFFFFFFFFFF1H",
    "VBESVGA.DRV640x480x16(2,12)v0.99.5.0-5D92-1.0.0.37N=ZZICZZIHZZIHZZIHZZDGZZGGZZGGZZGGZZZZZZZZZZZZZZZZZZIHZZIHZZGGZZGH0F",
    "VBESVGA.DRV800x600x16(2,12)v0.99.5.0-5D92-1.0.0.37N=ZZICZZIHZZIHZZIHZZDGZZGGZZGGZZGGZZZZZZZZZZZZZZZZZZIHZZIHZZGGZZGH0F",
    "VBESVGA.DRV640x480x24(6,12)v0.99.5.0-5D92-1.0.0.37N=ZZIHZZIHZZIHZZIHZZGGZZGGZZGGZZGGZZZZZZZZZZZZZZZZZZIGZZIHZZGHZZGH0U",
    "VBESVGA.DRV800x600x24(6,12)v0.99.5.0-5D92-1.0.0.37N=ZZIHZZIHZZIHZZIHZZGGZZGGZZGGZZGGZZZZZZZZZZZZZZZZZZIGZZIHZZGHZZGH0U",
    "VBESVGA.DRV1024x768x24(6,12)v0.99.5.0-5D92-1.0.0.37N=ZZIHZZIHZZIHZZIHZZGGZZGGZZGGZZGGZZZZZZZZZZZZZZZZZZIGZZIHZZGHZZGH0U",
]


def ensure_wing_profiles(win_ini_text: str) -> str:
    """Inject pre-computed WinG blitter profiles for both S3VSND.DRV and VBESVGA.DRV so WinG never stalls."""
    lines = win_ini_text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    out: list[str] = []
    in_wing = False
    found_wing = False
    existing_keys: set[str] = set()

    def flush_missing() -> None:
        for entry in WING_PRECALC_ENTRIES:
            k = entry.split("=", 1)[0].lower()
            if k not in existing_keys:
                out.append(entry)
                existing_keys.add(k)

    for ln in lines:
        s = ln.strip()
        if s.startswith("[") and s.endswith("]"):
            if in_wing:
                flush_missing()
                in_wing = False
            if s.lower() == "[wing]":
                in_wing = True
                found_wing = True
            out.append(ln)
            continue
        if in_wing and "=" in s:
            k = s.split("=", 1)[0].strip().lower()
            # Drop stale incomplete `=1` markers or old guessed VBESVGA entries
            if s.split("=", 1)[1].strip() == "1" or k.startswith("vbesvga.drv"):
                continue
            existing_keys.add(k)
        out.append(ln)
    if in_wing:
        flush_missing()
    elif not found_wing:
        out.append("")
        out.append("[WinG]")
        out.extend(WING_PRECALC_ENTRIES)
    return "\r\n".join(out) + "\r\n"


def _parse_imgmount_drive(autoexec: str, drive_letter: str) -> list[str]:
    """Return list of relative paths (under zip's root dir) from `imgmount <drive_letter>` lines."""
    items: list[str] = []
    dl = drive_letter.lower()
    for raw in autoexec.splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or line.lower().startswith("rem "):
            continue
        m = re.match(rf"^@?imgmount\s+{re.escape(dl)}\s+(.*)$", line, re.I)
        if not m:
            continue
        rest = m.group(1)
        rest = re.sub(r"\s+-(t|fs|ide|size)\s+\S+", "", rest, flags=re.I)
        try:
            toks = shlex.split(rest, posix=False)
        except ValueError:
            toks = rest.split()
        for tok in toks:
            tok = tok.strip('"').strip("'").replace("\\", "/")
            if not tok or tok.startswith("-"):
                continue
            parts = [p for p in tok.split("/") if p and p != "."]
            if len(parts) >= 3 and parts[0].lower() == "exowin3x":
                rel = "/".join(parts[2:])
            elif len(parts) >= 2:
                rel = "/".join(parts[-2:])
            else:
                rel = parts[-1]
            if rel not in items:
                items.append(rel)
    return items


def parse_imgmount_discs(autoexec: str) -> list[str]:
    """Return list of CD disc image relative paths from `imgmount d` lines."""
    return _parse_imgmount_drive(autoexec, "d")


def parse_imgmount_floppies(autoexec: str) -> list[str]:
    """Return list of floppy image relative paths from `imgmount a` lines."""
    return _parse_imgmount_drive(autoexec, "a")


def parse_imgmount_c_hdd(autoexec: str) -> str:
    """Return relative path to bootable HDD .img if `[autoexec]` uses `imgmount c <imgfile>`."""
    imgs = _parse_imgmount_drive(autoexec, "c")
    for p in imgs:
        if p.lower().endswith((".img", ".ima", ".vhd", ".hd")):
            return p
    return ""


def _detect_fat_partition_offset(img_path: Path) -> int:
    """Detect byte offset of the first FAT partition inside a raw DOSBox HDD .img (or 0 if superfloppy)."""
    with open(img_path, "rb") as f:
        sec0 = f.read(512)
    if len(sec0) < 512:
        return 0
    # Check if sector 0 is already a FAT boot sector (no MBR)
    if sec0[54:57] == b"FAT" or sec0[82:85] == b"FAT":
        return 0
    if sec0[510:512] == b"\x55\xAA":
        for p in range(4):
            ent = sec0[446 + p * 16 : 462 + p * 16]
            ptype = ent[4]
            lba = struct.unpack_from("<I", ent, 8)[0]
            if ptype in (0x01, 0x04, 0x06, 0x0B, 0x0C, 0x0E) and lba > 0:
                return lba * 512
    return 0


def _extract_hdd_img_autoexec_commands(raw_autoexec: str) -> str:
    """Convert an internal bootable DOS 6.22 .img AUTOEXEC.BAT into a synthetic [autoexec] block."""
    skip_prefixes = (
        "set sound=", "set blaster=", "set midi=", "set temp=", "set tmp=",
        "path", "prompt", "echo off", "cls", "rem ", "goto ", "exit",
        "c:\\sb16\\", "c:\\dos\\smartdrv", "smartdrv", "mscdex", "c:\\dos\\mscdex",
        "lh ", "loadhigh ", "keyb ", "mode ", "mouse", "ctmouse", "share",
    )
    out = ["[autoexec]"]
    for raw in raw_autoexec.splitlines():
        s = raw.strip()
        if not s:
            continue
        low = s.lstrip("@").strip().lower()
        if any(low.startswith(p) for p in skip_prefixes):
            continue
        if "ctrl-f9" in low or low in ("echo.", "echo", "pause"):
            continue
        out.append(s)
    return "\n".join(out) + "\n"


def fix_cue_file(cue_path: Path, folder: Path) -> None:
    """Fix FILE "..." references in a .cue so case, spaces, and missing extensions match extracted files."""
    if not cue_path.exists():
        return
    files_by_lower = {p.name.lower(): p.name for p in folder.iterdir() if p.is_file()}
    txt = cue_path.read_text(encoding="latin1", errors="ignore")

    def _resolve_target(orig_raw: str) -> str:
        orig = orig_raw.strip().replace("\\", "/")
        base = orig.split("/")[-1]
        real = files_by_lower.get(base.lower())
        if not real:
            for sfx in (".bin", ".img", ".iso"):
                real = files_by_lower.get(base.lower() + sfx)
                if real:
                    break
        if not real:
            bins = [p.name for p in folder.iterdir() if p.is_file() and (p.suffix.lower() in (".bin", ".img", ".iso") or p.stat().st_size > 10 * 1024 * 1024)]
            real = bins[0] if len(bins) == 1 else base
        return real

    new_txt = re.sub(r'FILE\s+"([^"]+)"', lambda m: f'FILE "{_resolve_target(m.group(1))}"', txt, flags=re.I)
    new_txt = re.sub(
        r'(?im)^(\s*FILE\s+)([^"\r\n]+?)(\s+(?:BINARY|MOTOROLA|AIFF|WAVE|MP3)\b)',
        lambda m: f'{m.group(1)}"{_resolve_target(m.group(2))}"{m.group(3)}',
        new_txt,
    )
    cue_path.write_bytes(new_txt.replace("\r\n", "\n").replace("\n", "\r\n").encode("latin1", errors="replace"))


def rewrite_ini_and_paths(text: str, short83: str, game_top_dirs: set[str]) -> str:
    """Rewrite C:\\<topdir> references to C:\\W3X\\<short83>\\<topdir>."""
    if not game_top_dirs:
        return text
    # Sort longest first
    alts = "|".join(re.escape(d) for d in sorted(game_top_dirs, key=len, reverse=True))
    # Match C:\<dir> followed by \, space, quote, semicolon, comma, =, EOL, or end
    pat = re.compile(rf'(?i)(?<![A-Za-z0-9_])C:\\({alts})(?=[\\/\s"\';,=\r\n]|$)')
    return pat.sub(rf'C:\\W3X\\{short83}\\\1', text)


def patch_system_ini(raw_text: str, mode: str, memsize_mb: int = 64) -> str:
    """Produce a clean SYSTEM.INI for either 's3' (MiSTer S3 Vision864) or 'vbe' (QEMU VBESVGA).

    Respects eXoWin3x dosbox.conf `memsize=` via Windows 3.1 `MaxPhysPage` (16 MB -> 1000,
    32 MB -> 2000, 64 MB -> 4000) so memory-sensitive 16-bit Win 3.1 games (e.g. Entomorph)
    see the exact physical RAM footprint expected by eXoWin3x.
    """
    max_phys_hex = f"{max(16, min(64, int(memsize_mb or 64))) * 256:X}"
    lines = raw_text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    # Preserve original game resolution and color depth (e.g. The Dark Eye requires 16-bit 64K colors!)
    orig_width, orig_height, orig_depth = 640, 480, 8
    m_cf = re.search(r"(?im)^\s*color-format\s*=\s*(\d+)", raw_text)
    if m_cf:
        cf = int(m_cf.group(1))
        if cf >= 24:
            orig_depth = 24
        elif cf >= 15:
            orig_depth = 16
    m_ss = re.search(r"(?im)^\s*screen-size\s*=\s*(\d+)", raw_text)
    if m_ss:
        ss = int(m_ss.group(1))
        if ss >= 1024:
            orig_width, orig_height = 1024, 768
        elif ss >= 800:
            orig_width, orig_height = 800, 600
    out: list[str] = []
    sec = ""
    seen_display_sec = False
    seen_vbe_sec = False
    seen_386_disp = False
    seen_boot_disp = False
    seen_boot_386grab = False
    seen_386_emm = False
    seen_386_maxphys = False
    seen_386_paging = False

    for ln in lines:
        s = ln.strip()
        if s.startswith("[") and s.endswith("]"):
            # Before leaving [boot] or [386Enh], inject missing required keys
            if sec == "boot":
                if not seen_boot_disp:
                    out.append("display.drv=S3VSND.DRV" if mode == "s3" else "display.drv=VBESVGA.DRV")
                    seen_boot_disp = True
                if mode == "vbe" and not seen_boot_386grab:
                    out.append("386grabber=VBEVMDIB.3GR")
                    seen_boot_386grab = True
            elif sec == "386enh":
                if not seen_386_disp:
                    out.append("display=VDDS3VSN.386" if mode == "s3" else "display=VDDVBE.386")
                    seen_386_disp = True
                if not seen_386_emm:
                    out.append("EMMExclude=C000-CFFF")
                    seen_386_emm = True
                if not seen_386_maxphys:
                    out.append(f"MaxPhysPage={max_phys_hex}")
                    seen_386_maxphys = True
                if not seen_386_paging:
                    out.append("Paging=On")
                    out.append("PagingDrive=C:")
                    seen_386_paging = True
            sec = s[1:-1].strip().lower()
            if sec == "display":
                seen_display_sec = True
                if mode == "vbe":
                    # skip old S3 [DISPLAY] section contents in VBE mode
                    continue
            elif sec == "vbesvga.drv":
                seen_vbe_sec = True
            out.append(s)
            continue

        if sec == "display" and mode == "vbe":
            continue

        low = s.lower()
        if sec == "boot":
            if low.startswith("display.drv="):
                out.append("display.drv=S3VSND.DRV" if mode == "s3" else "display.drv=VBESVGA.DRV")
                seen_boot_disp = True
                continue
            if low.startswith("386grabber=") and mode == "vbe":
                out.append("386grabber=VBEVMDIB.3GR")
                seen_boot_386grab = True
                continue
            if low.startswith("mouse.drv="):
                out.append("mouse.drv=mouse.drv")
                continue
            if low.startswith("shell=") and low != "shell=progman.exe":
                out.append("shell=progman.exe")
                continue
        elif sec == "386enh":
            if low.startswith("display="):
                out.append("display=VDDS3VSN.386" if mode == "s3" else "display=VDDVBE.386")
                seen_386_disp = True
                continue
            if low.startswith("emmexclude="):
                seen_386_emm = True
            elif low.startswith("maxphyspage="):
                out.append(f"MaxPhysPage={max_phys_hex}")
                seen_386_maxphys = True
                continue
            elif low.startswith("paging="):
                out.append("Paging=On")
                out.append("PagingDrive=C:")
                seen_386_paging = True
                continue
            elif low.startswith("pagingdrive="):
                continue
            # Drop DOSBox-specific or problematic 32-bit disk access VxDs on MS-DOS 7.1 FAT32
            if low.startswith(("32bitdiskaccess=", "32bitfileaccess=")):
                out.append(low.split("=")[0] + "=Off")
                continue
            if "wdctrl" in low or "vfat.386" in low:
                continue
        elif sec == "drivers":
            # Strip external intelligent-mode Roland MPU-401 driver (pops up modal hardware error
            # when no external intelligent MPU-401 card answers IRQ 2/9; SB16FM + SB16SND stay active)
            # and Pentium-only Voxware vct16151.acm (GPFs on authentic 486 / MiSTer z486 silicon)
            if "rdmpu401.drv" in low or "=mpu401.drv" in low or "vct16151.acm" in low:
                continue
        out.append(ln)

    if mode == "s3" and not seen_display_sec:
        out.extend([
            "",
            "[DISPLAY]",
            "dac-type=nbt",
            "polygon-support=on",
            "ellipse-support=on",
            "scache=on",
            "fastmmio=on",
            "screen-size=640",
            "color-format=8",
        ])
    elif mode == "vbe" and not seen_vbe_sec:
        out.extend([
            "",
            "[vbesvga.drv]",
            f"Width={orig_width}",
            f"Height={orig_height}",
            f"Depth={orig_depth}",
        ])
    return "\r\n".join(out) + "\r\n"


def _resolve_win_exe_arg(args: str, cwd: Path, game_root: Path, short83: str, on_cd: bool = False) -> tuple[str, str]:
    """Resolve Win3.1 exe args while preserving relative names in CWD so WIN /3 RUNEXIT keeps DOS CWD!

    Returns (resolved_args, optional_pre_cd_cmd).
    """
    parts = args.strip().split(None, 1)
    if not parts:
        return args, ""
    tok = parts[0]
    rest = (" " + parts[1]) if len(parts) > 1 else ""
    # Sierra AUTORUN.EXE wrapper spawns CD:<ProgramEXE> and exits immediately, causing RUNEXIT to close Win3.1!
    if tok.lower() in ("autorun", "autorun.exe") and cwd.is_dir():
        for p in cwd.iterdir():
            if p.is_file() and p.name.lower() == "autorun.inf":
                inf = p.read_text(encoding="latin1", errors="ignore")
                m_exe = re.search(r"(?im)^ProgramEXE\s*=\s*(?:CD:)?(\S+)", inf)
                m_dir = re.search(r"(?im)^ProgramInstallDir\s*=\s*(\S+)", inf)
                if m_exe:
                    exe_nm = m_exe.group(1).strip()
                    if m_dir:
                        dsub = m_dir.group(1).strip()
                        return f"D:\\{dsub}\\{exe_nm}{rest}", f"D:\r\nCD \\{dsub}"
                    return f"D:\\{exe_nm}{rest}", "D:"
    # Relative .\sub\app.exe -> strip leading .\ and resolve against cwd (or game_root if cwd didn't exist)
    if tok.startswith(".\\") or tok.startswith("./"):
        rel_sub = tok[2:].replace("/", "\\")
        base_dir = cwd if cwd.is_dir() else game_root
        try:
            cwd_rel = base_dir.relative_to(game_root).as_posix().replace("/", "\\")
        except ValueError:
            cwd_rel = ""
        full_rel = f"{cwd_rel}\\{rel_sub}" if cwd_rel and cwd_rel != "." else rel_sub
        # If target lives in a subdir, CD into its parent so CWD matches!
        target_p = game_root / full_rel.replace("\\", "/")
        if not target_p.exists():
            # Try matching .exe case-insensitively
            parent_p = target_p.parent
            if parent_p.is_dir():
                for ch in parent_p.iterdir():
                    if ch.is_file() and ch.name.lower() in (target_p.name.lower(), target_p.name.lower() + ".exe"):
                        target_p = ch
                        break
        if target_p.exists():
            par_rel = target_p.parent.relative_to(game_root).as_posix().replace("/", "\\")
            pre_cd = f"CD \\W3X\\{short83}\\{par_rel}" if par_rel and par_rel != "." else f"CD \\W3X\\{short83}"
            return f"{target_p.name}{rest}", pre_cd
        return f"C:\\W3X\\{short83}\\{full_rel}{rest}", ""
    if "\\" in tok or ":" in tok or "/" in tok:
        return args, ""
    if on_cd:
        # Keep bare exe name (D:\ or D:\subdir is already CWD and on PATH)
        return f"{tok}{rest}", ""
    # If exe exists in cur_cwd, keep its BARE filename so Windows preserves cur_cwd!
    for cand_name in (tok, tok + ".exe", tok + ".com"):
        for p in (cwd.iterdir() if cwd.is_dir() else []):
            if p.is_file() and p.name.lower() == cand_name.lower():
                return f"{p.name}{rest}", ""
    return args, ""


# Direct launchers for bare-WIN.COM games (which otherwise open an empty Program Manager)
BARE_WIN_DIRECT_OVERRIDES: dict[str, list[str]] = {
    "CREATURS": [
        "CD \\W3X\\CREATURS\\CREATURE",
        "C:\\WINDOWS\\WIN.COM /3 RUNEXIT LAUNCHER",
    ],
    "KQ5WIN": [
        "D:",
        "C:\\WINDOWS\\WIN.COM /3 RUNEXIT D:\\SCIKQ5.EXE C:\\W3X\\KQ5WIN\\SIERRA\\KQ5\\WIN\\WINRES.CFG",
    ],
    "KQ73X": [
        "C:",
        "CD \\W3X\\KQ73X\\SIERRA\\KQ7",
        "C:\\WINDOWS\\WIN.COM /3 D:\\SIERRAW.EXE -o C:\\W3X\\KQ73X\\SIERRA\\KQ7\\RESOURCE.WIN",
    ],
    "SQ63X": [
        "C:",
        "CD \\W3X\\SQ63X\\SIERRA\\SQ6",
        "C:\\WINDOWS\\WIN.COM /3 D:\\SIERRAW.EXE -o C:\\W3X\\SQ63X\\SIERRA\\SQ6\\RESOURCE.WIN",
    ],
    "DTWB": [
        "C:",
        "CD \\W3X\\DTWB\\TDTWB",
        "C:\\WINDOWS\\WIN.COM /3 TDTWB.EXE TDTWB1.MPL",
    ],
    "LIAMSTOR": [
        "D:",
        "CD \\PROGRAMS",
        "C:\\WINDOWS\\WIN.COM /3 RUNEXIT D:\\PROGRAMS\\PLAY.W16",
    ],
    "PRINCRAB": [
        "D:",
        "CD \\PROGRAMS",
        "C:\\WINDOWS\\WIN.COM /3 RUNEXIT D:\\PROGRAMS\\PLAY.W16",
    ],
    "JACKATIC": [
        "IF EXIST C:\\DOS\\SUBST.EXE C:\\DOS\\SUBST.EXE G: C:\\W3X\\JACKATIC",
        "G:",
        "CD \\GAMES\\KCE\\ATTIC",
        "C:\\WINDOWS\\WIN.COM /3 RUNEXIT ATTIC16.EXE",
        "C:",
        "IF EXIST C:\\DOS\\SUBST.EXE C:\\DOS\\SUBST.EXE G: /D >NUL",
    ],
    "HAUHOU": [
        "IF EXIST C:\\DOS\\SUBST.EXE C:\\DOS\\SUBST.EXE H: C:\\W3X\\HAUHOU\\cd",
        "H:",
        "CD \\",
        "C:\\WINDOWS\\WIN.COM /3 RUNEXIT H:\\HAUNTED.EXE",
        "C:",
        "IF EXIST C:\\DOS\\SUBST.EXE C:\\DOS\\SUBST.EXE H: /D >NUL",
    ],
    "MUPPETTR": [
        "IF EXIST C:\\DOS\\SUBST.EXE C:\\DOS\\SUBST.EXE G: C:\\W3X\\MUPPETTR",
        "G:",
        "CD \\ACTIVISN\\MTI\\DATA_MTI",
        "C:\\WINDOWS\\WIN.COM /3 G:\\ACTIVISN\\MTI\\DATA_MTI\\MTPLAY16.EXE MTI1.MPL",
        "C:",
        "IF EXIST C:\\DOS\\SUBST.EXE C:\\DOS\\SUBST.EXE G: /D >NUL",
    ],
    "DISJB3X": [
        "C:",
        "CD \\W3X\\DISJB3X\\GAMES\\JUNGBOOK",
        "C:\\WINDOWS\\WIN.COM /3 RUNEXIT JUNGLEW",
    ],
    "MSARC": [
        "ECHO Microsoft Arcade - Select Game:",
        "ECHO   1) Asteroids   2) Battlezone   3) Centipede   4) Missile Command   5) Tempest",
        "CHOICE /C:12345 /N /T:1,5 Choose [1-5]: ",
        "CD \\W3X\\MSARC\\ARCADE",
        "IF ERRORLEVEL 5 GOTO MS5",
        "IF ERRORLEVEL 4 GOTO MS4",
        "IF ERRORLEVEL 3 GOTO MS3",
        "IF ERRORLEVEL 2 GOTO MS2",
        "C:\\WINDOWS\\WIN.COM /3 RUNEXIT ASTEROID",
        "GOTO MSDONE",
        ":MS2",
        "C:\\WINDOWS\\WIN.COM /3 RUNEXIT BZ",
        "GOTO MSDONE",
        ":MS3",
        "C:\\WINDOWS\\WIN.COM /3 RUNEXIT CP",
        "GOTO MSDONE",
        ":MS4",
        "C:\\WINDOWS\\WIN.COM /3 RUNEXIT MC",
        "GOTO MSDONE",
        ":MS5",
        "C:\\WINDOWS\\WIN.COM /3 RUNEXIT TEMPEST",
        ":MSDONE",
    ],
    "2600P2": [
        "ECHO Activision's Atari 2600 Action Pack 2 - Select Game:",
        "ECHO   1) River Raid II  2) Enduro  3) Keystone Kapers  4) Atlantis  5) Megamania",
        "CHOICE /C:12345 /N /T:1,5 Choose [1-5]: ",
        "CD \\W3X\\2600P2\\ACTPACK2",
        "IF ERRORLEVEL 5 GOTO A5",
        "IF ERRORLEVEL 4 GOTO A4",
        "IF ERRORLEVEL 3 GOTO A3",
        "IF ERRORLEVEL 2 GOTO A2",
        "C:\\WINDOWS\\WIN.COM /3 RUNEXIT RIVRAID2",
        "GOTO ADONE",
        ":A2",
        "C:\\WINDOWS\\WIN.COM /3 RUNEXIT ENDURO",
        "GOTO ADONE",
        ":A3",
        "C:\\WINDOWS\\WIN.COM /3 RUNEXIT KEYSTONE",
        "GOTO ADONE",
        ":A4",
        "C:\\WINDOWS\\WIN.COM /3 RUNEXIT ATLANTIS",
        "GOTO ADONE",
        ":A5",
        "C:\\WINDOWS\\WIN.COM /3 RUNEXIT MEGAMAN",
        ":ADONE",
    ],
}


def inspect_cd_iso9660(cd_dir: Path | None) -> tuple[bool, set[str], bool]:
    """Inspect ISO9660 disc images in `cd_dir` from first principles.

    Returns (has_associated_files, cd_dirs_lower, iso_parsed):
      - has_associated_files: True if ANY directory record on the ISO9660 tree has
        file flag bit 2 (0x04 = Associated File, used by Mac/PC hybrid CDs for
        resource forks). SHSUCDX misreads associated files as the primary file;
        Microsoft MSCDEX.EXE skips them properly.
      - cd_dirs_lower: Set of lowercase relative directory paths (using '/') present
        on the disc (used to drop bogus DOSBox `cd <shortdir>` commands on D:).
      - iso_parsed: True if at least one ISO9660 Primary Volume Descriptor was read.
    """
    if not cd_dir or not cd_dir.is_dir():
        return False, set(), False
    has_assoc = False
    cd_dirs: set[str] = set()
    iso_parsed = False

    def _scan_one(img_path: Path) -> None:
        nonlocal has_assoc, iso_parsed
        try:
            fsize = img_path.stat().st_size
            if fsize < 2048 * 18:
                return
            with open(img_path, "rb") as f:
                # Auto-detect ISO9660 sector stride & user-data offset via PVD at LBA 16
                stride = 0
                data_off = 0
                pvd = b""
                for cand_stride, cand_off in ((2048, 0), (2352, 16), (2352, 24), (2336, 8)):
                    pos = 16 * cand_stride + cand_off
                    if pos + 2048 > fsize:
                        continue
                    f.seek(pos)
                    blk = f.read(2048)
                    if blk[0:7] == b"\x01CD001\x01":
                        stride, data_off, pvd = cand_stride, cand_off, blk
                        break
                if not stride:
                    return
                iso_parsed = True

                def read_extent(lba: int, length: int) -> bytes:
                    if length <= 0 or length > 2 * 1024 * 1024:
                        return b""
                    n_sec = (length + 2047) // 2048
                    out = bytearray()
                    for i in range(n_sec):
                        pos = (lba + i) * stride + data_off
                        if pos + 2048 > fsize:
                            break
                        f.seek(pos)
                        out.extend(f.read(2048))
                    return bytes(out[:length])

                root_lba = struct.unpack_from("<I", pvd, 156 + 2)[0]
                root_len = struct.unpack_from("<I", pvd, 156 + 10)[0]
                visited: set[int] = set()
                queue: list[tuple[int, int, str, int]] = [(root_lba, root_len, "", 0)]
                while queue:
                    lba, length, prefix, depth = queue.pop(0)
                    if lba in visited or depth > 6:
                        continue
                    visited.add(lba)
                    buf = read_extent(lba, length)
                    pos = 0
                    blen = len(buf)
                    while pos < blen:
                        rec_len = buf[pos]
                        if rec_len == 0:
                            # Padding to next 2048-byte sector boundary
                            pos = ((pos // 2048) + 1) * 2048
                            continue
                        if pos + rec_len > blen or rec_len < 34:
                            break
                        flags = buf[pos + 25]
                        name_len = buf[pos + 32]
                        raw_name = buf[pos + 33 : pos + 33 + name_len]
                        if flags & 0x04:
                            # Only flag Mac/PC hybrid collision when a PC-relevant file has an associated fork
                            # (avoids needlessly forcing slow real-mode MSCDEX on huge 1,000-file Director dirs
                            # like IRISAS/IRISSA where only unused Mac .AD1/.ADV forks have flags&4).
                            if raw_name not in (b"\x00", b"\x01"):
                                nm_a = raw_name.decode("latin1", errors="ignore").split(";")[0].lower()
                                if nm_a.endswith((".exe", ".dll", ".dir", ".dxr", ".mov", ".avi", ".wav", ".bmp", ".ini", ".cfg", ".dat", ".rsc")):
                                    has_assoc = True
                        if raw_name not in (b"\x00", b"\x01"):
                            nm = raw_name.decode("latin1", errors="ignore").split(";")[0].rstrip(".").lower()
                            if nm and (flags & 0x02):  # directory
                                rel = f"{prefix}/{nm}" if prefix else nm
                                cd_dirs.add(rel)
                                cd_dirs.add(nm)
                                sub_lba = struct.unpack_from("<I", buf, pos + 2)[0]
                                sub_len = struct.unpack_from("<I", buf, pos + 10)[0]
                                queue.append((sub_lba, sub_len, rel, depth + 1))
                        pos += rec_len
        except OSError:
            return

    for p in sorted(cd_dir.iterdir()):
        if p.is_file() and p.suffix.lower() in (".bin", ".iso", ".img"):
            _scan_one(p)
    return has_assoc, cd_dirs, iso_parsed


SYSTEM_GRP_FILES = frozenset({
    "main.grp", "access~1.grp", "accessor.grp", "games.grp", "startup.grp",
    "sb16.grp", "audiosof.grp", "wingsdk.grp", "quicktim.grp", "applicat.grp",
    "network.grp", "win32app.grp", "win32s.grp", "vfw.grp", "video.grp",
    "msvideo.grp", "creative.grp", "soundb.grp", "soundbl.grp", "xingmpeg.grp",
    "s3.grp", "s3util.grp", "odbc.grp",
})


def parse_win31_grp_items(grp_bytes: bytes) -> list[tuple[str, str, str]]:
    """Parse a Windows 3.1 Program Manager .GRP file (PMCC format) into (name, command, workdir).

    Reads ITEMDATA (+18 pName, +20 pCommand, +22 pIconPath) AND trailing Win3.1 TAG_PATH
    (id=0x8101) working directory tags so apps whose working dir differs from pCommand's
    folder (e.g. Ninja Nanny C:\\ninja\\, Wallobee Jack C:\\WALLOBEE\\BINGI\\, Full Tilt 2)
    preserve their exact Program Manager working directory and executable resolution.
    """
    if len(grp_bytes) < 36 or grp_bytes[:4] != b"PMCC":
        return []
    cb_group = struct.unpack_from("<H", grp_bytes, 6)[0]
    c_items = struct.unpack_from("<H", grp_bytes, 32)[0]

    def _cstr(off: int) -> str:
        if off <= 0 or off >= len(grp_bytes):
            return ""
        end = grp_bytes.find(b"\x00", off)
        if end < 0:
            end = len(grp_bytes)
        return grp_bytes[off:end].decode("cp437", errors="ignore").strip()

    # Parse trailing Win3.1 Program Manager tags (0x8101 = ID_PATH working directory)
    tag_paths: dict[int, str] = {}
    if 36 <= cb_group < len(grp_bytes):
        pos = cb_group
        while pos + 6 <= len(grp_bytes):
            tid, witem, cb = struct.unpack_from("<HHH", grp_bytes, pos)
            if tid == 0xFFFF or cb < 6 or pos + cb > len(grp_bytes):
                break
            if tid == 0x8101:
                raw_p = grp_bytes[pos + 6 : pos + cb].split(b"\x00", 1)[0].decode("cp437", errors="ignore").strip()
                if raw_p:
                    tag_paths[witem] = raw_p
            pos += cb

    items: list[tuple[str, str, str]] = []
    for i in range(min(c_items, 64)):
        ptr_off = 34 + i * 2
        if ptr_off + 2 > len(grp_bytes):
            break
        item_off = struct.unpack_from("<H", grp_bytes, ptr_off)[0]
        if item_off == 0 or item_off + 24 > len(grp_bytes):
            continue
        p_name, p_cmd, p_icon = struct.unpack_from("<HHH", grp_bytes, item_off + 18)
        name = _cstr(p_name)
        cmd = _cstr(p_cmd)
        icon = _cstr(p_icon)
        if cmd:
            wdir = tag_paths.get(i, "").rstrip("\\")
            if len(wdir) == 2 and wdir[1] == ":":
                wdir += "\\"
            exe_tok = cmd.split()[0].strip('"')
            # If pCommand has no directory or disagrees with TAG_PATH while pIconPath is the real EXE in TAG_PATH
            if icon and icon.lower().endswith(".exe") and wdir:
                icon_dir = icon.rsplit("\\", 1)[0] if "\\" in icon else ""
                exe_dir = exe_tok.rsplit("\\", 1)[0] if "\\" in exe_tok else ""
                if icon_dir.lower() == wdir.rstrip("\\").lower() and exe_dir.lower() != wdir.rstrip("\\").lower():
                    rest_args = cmd[len(cmd.split()[0]):]
                    cmd = icon + rest_args
                    exe_tok = icon
            if not wdir and "\\" in exe_tok:
                wdir = exe_tok.rsplit("\\", 1)[0]
                if len(wdir) == 2 and wdir[1] == ":":
                    wdir += "\\"
            items.append((name or cmd, cmd, wdir))
    return items


def _auto_bare_win_cmds(
    grp_items: list[tuple[str, str, str]],
    short83: str,
    game_top_dirs: set[str],
    game_dir: Path | None = None,
) -> list[str]:
    """Build direct WIN /3 launch commands from Win3.1 Program Manager .GRP items."""
    skip_words = (
        "readme", "read me", "uninstall", "deinstal", "remove", "setup", "install",
        "register", "registration", "online reg", "help", "manual", "notepad", "winhelp",
        "write.exe", "wri", "txt", "hlp", "palanim", "wavestudio", "loadwing", "smartmon",
        "mwav", "freecell", "xingmpeg", "quicktime", "network setup", "creative ",
        "sb configuration", "soundo'le", "tutorial", "catalog",
    )
    skip_paths = ("\\sb16\\", "\\windows\\", "\\drivers\\", "\\wing\\", "\\win32app\\freecell\\")
    game_items: list[tuple[str, str, str]] = []
    seen_cmds: set[str] = set()
    for name, cmd, wdir in grp_items:
        low_n = name.lower()
        low_c = cmd.lower()
        if any(w in low_n or w in low_c for w in skip_words):
            continue
        if any(sp in low_c for sp in skip_paths):
            continue
        if not re.search(r"\.(exe|com)\b", low_c):
            continue
        if low_c in seen_cmds:
            continue
        seen_cmds.add(low_c)
        game_items.append((name, cmd, wdir))
    if not game_items:
        return []
    # Prefer native Windows executables ahead of DOS-in-Windows wrapper stubs (e.g. Pinball Builder rundos.exe)
    game_items.sort(key=lambda it: (1 if ("rundos.exe" in it[1].lower() or " -dos" in it[0].lower()) else 0))

    def _cmd_for_item(cmd: str, wdir: str) -> list[str]:
        cmd_r = rewrite_ini_and_paths(cmd, short83, game_top_dirs)
        wdir_r = rewrite_ini_and_paths(wdir, short83, game_top_dirs)
        # If cmd_r points to a C:\W3X\... exe that doesn't exist, check if wdir_r has it (e.g. FTILT2 MAD\MAD.EXE)
        if game_dir is not None:
            parts = cmd_r.split()
            exe0 = parts[0].strip('"')
            m_rel = re.match(rf"(?i)^C:\\W3X\\{re.escape(short83)}\\(.*)$", exe0)
            if m_rel:
                rel_p = Path(m_rel.group(1).replace("\\", "/"))
                if not (game_dir / rel_p).is_file():
                    cand_name = rel_p.name.lower()
                    for hit in game_dir.rglob("*"):
                        if hit.is_file() and hit.name.lower() == cand_name:
                            rel_hit = hit.relative_to(game_dir).as_posix().replace("/", "\\")
                            parts[0] = f"C:\\W3X\\{short83}\\{rel_hit}"
                            cmd_r = " ".join(parts)
                            wdir_r = f"C:\\W3X\\{short83}\\{hit.parent.relative_to(game_dir).as_posix().replace('/', '\\\\')}" if hit.parent != game_dir else f"C:\\W3X\\{short83}"
                            break
        seq: list[str] = []
        if wdir_r:
            if len(wdir_r) >= 2 and wdir_r[1] == ":":
                seq.append(wdir_r[:2].upper())
                sub = wdir_r[2:].strip("\\")
                if sub:
                    seq.append(f"CD \\{sub}")
            else:
                seq.append(f"CD {wdir_r}")
        # Launching D:\... apps directly via WIN /3 (without RUNEXIT) preserves D:\... working dir (e.g. Magic Tales PLAY.W16)
        exe_head = cmd_r.split()[0].strip('"').upper()
        if exe_head.startswith("D:\\") and wdir_r.upper().startswith("D:\\"):
            seq.append(f"C:\\WINDOWS\\WIN.COM /3 {cmd_r}")
        else:
            seq.append(f"C:\\WINDOWS\\WIN.COM /3 RUNEXIT {cmd_r}")
        return seq

    if len(game_items) == 1:
        return _cmd_for_item(game_items[0][1], game_items[0][2])
    # Multi-game compilation (2..9 executables): auto-generate FreeDOS CHOICE menu
    choices = game_items[:9]
    keys = "".join(str(i) for i in range(1, len(choices) + 1))
    out = ["ECHO Select Game:"]
    for i, (nm, _, _) in enumerate(choices, 1):
        out.append(f"ECHO   {i}) {nm}")
    out.append(f"CHOICE /C:{keys} /N /T:1,5 Choose [1-{len(choices)}]: ")
    for i in range(len(choices), 1, -1):
        out.append(f"IF ERRORLEVEL {i} GOTO G{i}")
    out.extend(_cmd_for_item(choices[0][1], choices[0][2]))
    out.append("GOTO GDONE")
    for i in range(2, len(choices) + 1):
        out.append(f":G{i}")
        out.extend(_cmd_for_item(choices[i - 1][1], choices[i - 1][2]))
        out.append("GOTO GDONE")
    out.append(":GDONE")
    return out


def convert_dosbox_autoexec_to_bat(
    autoexec: str,
    short83: str,
    game_dir: Path,
    cd_rel_paths: list[str],
    game_top_dirs: set[str],
    cd_dir: Path | None = None,
    grp_items: list[tuple[str, str, str]] | None = None,
    floppy_rel_paths: list[str] | None = None,
    cd_mount_subdir: str | None = None,
) -> tuple[str, str]:
    """Generate 1_Start.bat (interactive/full) and _AUTO.BAT (direct game launch helper)."""
    lines: list[str] = [
        "@ECHO OFF",
        "C:",
    ]
    # Unload DOSLFNM before WIN /3 (prevents LFN TSR interference with 386 Enhanced Mode)
    lines.append("IF EXIST C:\\MYMENU\\UTILS\\DOSLFNM.COM C:\\MYMENU\\UTILS\\DOSLFNM.COM /u >NUL")

    # Inspect actual ISO9660 disc metadata (associated-file flags & directory tree)
    cd_has_assoc, cd_dirs, cd_iso_parsed = inspect_cd_iso9660(cd_dir) if cd_rel_paths else (False, set(), False)
    cd_sub = cd_mount_subdir or short83.lower()

    # Mount CD-ROM via MiSTer IMGSET if game uses a CD
    if cd_rel_paths:
        disc1 = cd_rel_paths[0]
        lines.append(f'CALL imgtry ide10 D "/cd/{cd_sub}/{disc1}"')
        if len(cd_rel_paths) > 1:
            lines.append(f"ECHO Note: {len(cd_rel_paths)} CDs available in /cd/{cd_sub}/ (swap via OSD IDE 1:0 when prompted).")

    # Mount Floppy via MiSTer IMGSET if game uses `imgmount a`
    if floppy_rel_paths:
        flp1 = floppy_rel_paths[0]
        lines.append(f'CALL imgtry fdd0 A "/floppy/{short83.lower()}/{flp1}"')
        if len(floppy_rel_paths) > 1:
            lines.append(f"ECHO Note: {len(floppy_rel_paths)} floppies available in /floppy/{short83.lower()}/ (swap via OSD FDD0 when prompted).")

    # Apply per-game Windows INI + REG.DAT snapshot + active display driver (S3 default, VBE if USE_VBE.FLG)
    # CRITICAL: MS-DOS 7.1 `COPY /Y src\*.INI C:\WINDOWS` MUST NOT have a trailing backslash on C:\WINDOWS!
    lines.append(f"COPY /Y C:\\W3X\\{short83}\\_WININI\\*.INI C:\\WINDOWS >NUL")
    lines.append(f"IF EXIST C:\\W3X\\{short83}\\_WININI\\REG.DAT COPY /Y C:\\W3X\\{short83}\\_WININI\\REG.DAT C:\\WINDOWS\\REG.DAT >NUL")
    lines.append(f"IF EXIST C:\\W3X\\USE_VBE.FLG COPY /Y C:\\W3X\\{short83}\\_WININI\\SYS_VBE.INI C:\\WINDOWS\\SYSTEM.INI >NUL")
    lines.append(f"IF NOT EXIST C:\\W3X\\USE_VBE.FLG COPY /Y C:\\W3X\\{short83}\\_WININI\\SYS_S3.INI C:\\WINDOWS\\SYSTEM.INI >NUL")
    # Mac/PC hybrid CDs have ISO9660 Associated Files (FLAGS&4) that SHSUCDX misreads; swap to MSCDEX.EXE automatically!
    # Always pass /M:36 (72 KB sector cache) so large ISO9660 directories (e.g. IRISSA 29-sector DISCOVRY/) don't thrash /M:5!
    if cd_has_assoc:
        lines.append("IF EXIST C:\\DRIVERS\\SHSUCDX.COM C:\\DRIVERS\\SHSUCDX.COM /u >NUL")
        lines.append("IF EXIST C:\\DOS\\MSCDEX.EXE C:\\DOS\\MSCDEX.EXE /D:IDE-CD /L:D /M:36 >NUL")

    # Move into game root
    lines.append(f"CD \\W3X\\{short83}")

    # Parse [autoexec] commands (also detect folder-as-CD `mount d` and floppy `mount a` with shlex for quoted paths!)
    mount_d_rel = ""
    mount_a_rel = ""
    for raw in autoexec.splitlines():
        s = raw.strip()
        if not s or s.startswith("#"):
            continue
        m_mnt = re.match(r"^@?mount\s+([da])\s+(.*)$", s, re.I)
        if m_mnt:
            drv = m_mnt.group(1).lower()
            rest = m_mnt.group(2)
            try:
                toks = shlex.split(rest, posix=False)
            except ValueError:
                toks = rest.split()
            if toks:
                tok = toks[0].strip('"').strip("'").replace("\\", "/")
                parts = [p for p in tok.split("/") if p and p != "."]
                if len(parts) >= 3 and parts[0].lower() == "exowin3x":
                    rel = "\\".join(parts[2:])
                elif parts:
                    rel = parts[-1]
                else:
                    rel = ""
                if drv == "d" and not cd_rel_paths and rel:
                    mount_d_rel = rel
                elif drv == "a" and not floppy_rel_paths and rel:
                    mount_a_rel = rel

    if mount_d_rel:
        lines.append("IF EXIST C:\\DRIVERS\\SHSUCDX.COM C:\\DRIVERS\\SHSUCDX.COM /u >NUL")
        lines.append(f"IF EXIST C:\\DOS\\SUBST.EXE C:\\DOS\\SUBST.EXE D: C:\\W3X\\{short83}\\{mount_d_rel}")
    if mount_a_rel:
        lines.append(f"IF EXIST C:\\DOS\\SUBST.EXE C:\\DOS\\SUBST.EXE A: C:\\W3X\\{short83}\\{mount_a_rel}")

    extra_path_dirs: list[str] = []
    cmd_lines: list[str] = []
    cur_cwd = game_dir
    on_cd = False
    if short83 in BARE_WIN_DIRECT_OVERRIDES:
        cmd_lines.extend(BARE_WIN_DIRECT_OVERRIDES[short83])
        if any(x.strip().upper() == "D:" for x in cmd_lines):
            on_cd = True
    else:
        for raw in autoexec.splitlines():
            s = raw.strip()
            if not s or s.lower() == "[autoexec]" or s.startswith("#"):
                continue
            low = s.lower().lstrip("@").strip()
            if low.startswith(("mount ", "imgmount ", "boot ", "exit", "c:", "cls", "keyb ", "mixer ", "ver ", "cycles ", "aspect ", "fakeshar")):
                continue
            # Strip DOSBox-only `pause` prompts & Ctrl-F4/Ctrl-F9 notices (MiSTer uses OSD IDE 1:0, not Ctrl-F4!)
            if low == "pause" or low.startswith("pause "):
                continue
            if low.startswith("echo") and ("ctrl-f4" in low or "ctrl-f9" in low or "switch cd" in low or "switch disc" in low or "change cd" in low):
                continue
            if low.startswith("path=") or low.startswith("path ") or low.startswith("set path="):
                rhs = re.sub(r"^(?:set\s+)?path[=\s]+", "", low, flags=re.I)
                for p in rhs.split(";"):
                    p = p.strip().rstrip("\\")
                    if not p or p in ("c:", "z:", "c:\\windows", "c:\\dos"):
                        continue
                    p_rew = rewrite_ini_and_paths(p, short83, game_top_dirs)
                    if p_rew not in extra_path_dirs:
                        extra_path_dirs.append(p_rew)
                continue
            s_clean = s.lstrip("@").strip()
            if s_clean.lower() == "d:":
                on_cd = True
                cmd_lines.append("D:")
                if "D:\\" not in extra_path_dirs:
                    extra_path_dirs.append("D:\\")
                continue
            m_cd = re.match(r"^cd\s+(.+)$", s_clean, re.I)
            if m_cd:
                sub = m_cd.group(1).strip().strip('"').replace("\\", "/")
                if on_cd:
                    # Skip bogus eXoWin3x shortdir CDs on D: that don't actually exist on the CD ISO9660 tree
                    sub_norm = sub.strip("/").lower()
                    if cd_iso_parsed:
                        if sub_norm not in cd_dirs:
                            continue
                    elif sub_norm == short83.lower():
                        continue
                    cmd_lines.append(s_clean)
                    extra_path_dirs.append("D:\\" + sub.replace("/", "\\"))
                    continue
                if sub == "..":
                    if cur_cwd != game_dir:
                        cur_cwd = cur_cwd.parent
                    cmd_lines.append(s_clean)
                    continue
                # Case-insensitive directory step on C:\W3X\<short83>
                cand = cur_cwd
                ok_all = True
                for seg in sub.strip("/").split("/"):
                    if not seg or seg == ".":
                        continue
                    nxt = None
                    if cand.is_dir():
                        for ch in cand.iterdir():
                            if ch.is_dir() and ch.name.lower() == seg.lower():
                                nxt = ch
                                break
                    if nxt is None:
                        ok_all = False
                        break
                    cand = nxt
                if ok_all:
                    cur_cwd = cand
                    cmd_lines.append(s_clean)
                continue
            if re.match(r"^win(\.com)?\s+", s_clean, re.I):
                args = re.sub(r"^win(\.com)?\s+", "", s_clean, flags=re.I)
                args = rewrite_ini_and_paths(args, short83, game_top_dirs)
                m_re = re.match(r"^runexit(\.exe)?\s+(.*)$", args, re.I)
                if m_re:
                    exe_args, pre_cd = _resolve_win_exe_arg(m_re.group(2), cur_cwd, game_dir, short83, on_cd=on_cd)
                    if pre_cd:
                        cmd_lines.extend(pre_cd.split("\r\n"))
                    cmd_lines.append(f"C:\\WINDOWS\\WIN.COM /3 RUNEXIT {exe_args}")
                else:
                    exe_args, pre_cd = _resolve_win_exe_arg(args, cur_cwd, game_dir, short83, on_cd=on_cd)
                    if pre_cd:
                        cmd_lines.extend(pre_cd.split("\r\n"))
                    cmd_lines.append(f"C:\\WINDOWS\\WIN.COM /3 {exe_args}")
            elif re.match(r"^win(\.com)?$", s_clean, re.I):
                auto_cmds = _auto_bare_win_cmds(grp_items or [], short83, game_top_dirs, game_dir=game_dir)
                if auto_cmds:
                    cmd_lines.extend(auto_cmds)
                    if any(x.strip().upper() == "D:" for x in auto_cmds):
                        on_cd = True
                else:
                    cmd_lines.append("C:\\WINDOWS\\WIN.COM /3")
            else:
                s_rew = rewrite_ini_and_paths(s_clean, short83, game_top_dirs)
                cmd_lines.append(s_rew)

    # Always include current game subdir & cd subdir on PATH (strictly <= 120 chars for MS-DOS COMMAND.COM 127-char limit!)
    for sub in game_top_dirs:
        if sub.lower() in ("apps", "win32app"):
            continue
        p_sub = f"C:\\W3X\\{short83}\\{sub}"
        if p_sub.lower() not in [x.lower() for x in extra_path_dirs]:
            extra_path_dirs.append(p_sub)
    if on_cd and "D:\\" not in extra_path_dirs:
        extra_path_dirs.insert(0, "D:\\")
    base_path = f"C:\\;C:\\WINDOWS;C:\\W3X\\{short83}"
    for ep in extra_path_dirs:
        if len(f"SET PATH={base_path};{ep}") <= 122:
            base_path += ";" + ep
    lines.append(f"SET PATH={base_path}")
    lines.append("SET TEMP=C:\\TMP")
    lines.append("SET TMP=C:\\TMP")
    lines.extend(cmd_lines)
    # Restore SUBST / SHSUCDX / PATH / DOSLFNM after Windows exits back to MyMenu
    if mount_a_rel:
        lines.append("IF EXIST C:\\DOS\\SUBST.EXE C:\\DOS\\SUBST.EXE A: /D >NUL")
    if mount_d_rel:
        lines.append("IF EXIST C:\\DOS\\SUBST.EXE C:\\DOS\\SUBST.EXE D: /D >NUL")
        lines.append("IF EXIST C:\\DRIVERS\\SHSUCDX.COM C:\\DRIVERS\\SHSUCDX.COM /D:IDE-CD /L:D /V /C >NUL")
    lines.append("SET PATH=C:\\;C:\\WINDOWS;C:\\DOS;C:\\DRIVERS;C:\\DRIVERS\\HW;C:\\MYMENU;C:\\MYMENU\\UTILS")
    lines.append("IF EXIST C:\\MYMENU\\UTILS\\DOSLFNM.COM LOADHIGH C:\\MYMENU\\UTILS\\DOSLFNM.COM >NUL")
    lines.append("C:")
    return "\r\n".join(lines) + "\r\n", "\n".join(cmd_lines)


def patch_tp7_crt_runtime_200(exe_path: Path) -> bool:
    """Fix Borland Turbo Pascal 7 CRT.TPU 'Runtime error 200' divide-by-zero on fast 486/z486/Pentium CPUs.

    Replaces `F7 D0 F7 D2 B9 37 00 F7 F1` (`NOT AX; NOT DX; MOV CX,55; DIV CX`)
    with `31 D2 0C 40 B9 37 00 F7 F1` (`XOR DX,DX; OR AL,0x40; MOV CX,55; DIV CX`),
    preserving a `.ORG` backup of the original unmodified executable.
    """
    try:
        sz = exe_path.stat().st_size
        if sz < 4096 or sz > 4 * 1024 * 1024:
            return False
        data = exe_path.read_bytes()
        sig = b"\xf7\xd0\xf7\xd2\xb9\x37\x00\xf7\xf1"
        pos = data.find(sig)
        if pos < 0:
            return False
        org = exe_path.with_suffix(".ORG")
        if not org.exists():
            org.write_bytes(data)
        patched = data[:pos] + b"\x31\xd2\x0c\x40\xb9\x37\x00\xf7\xf1" + data[pos + len(sig):]
        exe_path.write_bytes(patched)
        return True
    except OSError:
        return False


def patch_game_run_bats(game_dir: Path, short83: str, game_top_dirs: set[str]) -> None:
    """Patch run.bat, .bat/.ini/.win/.cfg, and TP7 CRT Runtime Error 200 EXEs inside C:\\W3X\\<short83>\\."""
    for p in game_dir.rglob("*"):
        if not p.is_file():
            continue
        ext = p.suffix.lower()
        if ext == ".exe":
            patch_tp7_crt_runtime_200(p)
            continue
        if ext not in TEXT_REWRITE_EXTS or p.stat().st_size > 2 * 1024 * 1024:
            continue
        if p.name.upper() == "START.BAT":
            continue
        raw = p.read_bytes()
        if b"\x00" in raw[:512]:
            continue
        txt = raw.decode("latin1", errors="ignore")
        new_txt = rewrite_ini_and_paths(txt, short83, game_top_dirs)
        if ext == ".bat":
            fixed_lines = []
            cur_cwd = p.parent
            for ln in new_txt.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
                s = ln.strip()
                m_cd = re.match(r"^@?cd\s+(.+)$", s, re.I)
                if m_cd:
                    sub = m_cd.group(1).strip().strip('"').replace("\\", "/")
                    if sub == "..":
                        if cur_cwd != game_dir:
                            cur_cwd = cur_cwd.parent
                    elif not sub.startswith("/"):
                        cand = cur_cwd
                        for seg in sub.split("/"):
                            if not seg or seg == ".":
                                continue
                            nxt = None
                            if cand.is_dir():
                                for ch in cand.iterdir():
                                    if ch.is_dir() and ch.name.lower() == seg.lower():
                                        nxt = ch
                                        break
                            cand = nxt if nxt else (cand / seg)
                        cur_cwd = cand
                m = re.match(r"^(@?)(?:c:\\windows\\)?win(\.com)?\s+(?:/3\s+)?(.*)$", s, re.I)
                if m:
                    args = m.group(3)
                    m_re = re.match(r"^(?:c:\\)?runexit(\.exe)?\s+(.*)$", args, re.I)
                    if m_re:
                        exe_args, pre_cd = _resolve_win_exe_arg(m_re.group(2), cur_cwd, game_dir, short83)
                        if pre_cd:
                            fixed_lines.extend(pre_cd.split("\r\n"))
                        fixed_lines.append(f"{m.group(1)}C:\\WINDOWS\\WIN.COM /3 RUNEXIT {exe_args}")
                    else:
                        exe_args, pre_cd = _resolve_win_exe_arg(args, cur_cwd, game_dir, short83)
                        if pre_cd:
                            fixed_lines.extend(pre_cd.split("\r\n"))
                        fixed_lines.append(f"{m.group(1)}C:\\WINDOWS\\WIN.COM /3 {exe_args}")
                elif re.match(r"^@?win(\.com)?$", s, re.I):
                    fixed_lines.append("C:\\WINDOWS\\WIN.COM /3")
                elif re.match(r"^@?pause(\s+.*)?$", s, re.I):
                    # Drop blocking DOSBox pause lines inside run.bat too
                    continue
                elif re.match(r"^@?exit(\s+.*)?$", s, re.I):
                    # Never kill outer COMMAND.COM /C before 1_Start.bat cleanup runs!
                    fixed_lines.append("goto __BATEND")
                else:
                    # Fix DOSBox `if errorlevel = N` (invalid in real MS-DOS COMMAND.COM!!)
                    ln2 = re.sub(r"(?i)\bif\s+errorlevel\s*=\s*(\d+)", r"if errorlevel \1", ln)
                    fixed_lines.append(ln2)
            if "goto __BATEND" in fixed_lines:
                fixed_lines.append(":__BATEND")
            new_txt = "\r\n".join(fixed_lines) + "\r\n"
        if new_txt != txt:
            p.write_bytes(new_txt.encode("latin1", errors="replace"))


def fix_fat32_fsinfo(vhd_path: Path, part_offset: int = 1048576) -> None:
    with open(vhd_path, "r+b") as f:
        f.seek(part_offset)
        bpb = f.read(512)
        if len(bpb) < 512 or bpb[82:87] != b"FAT32":
            return
        bps = struct.unpack_from("<H", bpb, 11)[0]
        spc = bpb[13]
        rsvd = struct.unpack_from("<H", bpb, 14)[0]
        num_fats = bpb[16]
        tot_sec = struct.unpack_from("<I", bpb, 32)[0]
        fat_sz = struct.unpack_from("<I", bpb, 36)[0]
        fsinfo_sec = struct.unpack_from("<H", bpb, 48)[0]
        bk_boot = struct.unpack_from("<H", bpb, 50)[0]
        count_clusters = (tot_sec - (rsvd + num_fats * fat_sz)) // spc
        f.seek(part_offset + rsvd * bps)
        fat = f.read(fat_sz * bps)
        total_entries = min(count_clusters + 2, len(fat) // 4)
        free_cnt = 0
        nxt_free = 0xFFFFFFFF
        words = memoryview(fat).cast("I")
        for clus in range(2, total_entries):
            if (words[clus] & 0x0FFFFFFF) == 0:
                free_cnt += 1
                if nxt_free == 0xFFFFFFFF:
                    nxt_free = clus
        for sec in (fsinfo_sec, bk_boot + fsinfo_sec if bk_boot else 0):
            if sec == 0:
                continue
            off = part_offset + sec * bps
            f.seek(off)
            fsi = bytearray(f.read(512))
            if (
                len(fsi) == 512
                and struct.unpack_from("<I", fsi, 0)[0] == 0x41615252
                and struct.unpack_from("<I", fsi, 484)[0] == 0x61417272
            ):
                struct.pack_into("<I", fsi, 488, free_cnt)
                struct.pack_into("<I", fsi, 492, nxt_free)
                f.seek(off)
                f.write(fsi)


def make_vhd_footer(size_bytes: int) -> bytes:
    """Create a valid 512-byte Connectix/Microsoft fixed-VHD footer."""
    total_sectors = size_bytes // 512
    # Standard CHS calculation per VHD spec
    if total_sectors > 65535 * 16 * 255:
        total_sectors = 65535 * 16 * 255
    if total_sectors >= 65535 * 16 * 63:
        spt = 255
        heads = 16
        cyl_times_heads = total_sectors // spt
    else:
        spt = 17
        cyl_times_heads = total_sectors // spt
        heads = (cyl_times_heads + 1023) // 1024
        if heads < 4:
            heads = 4
        if cyl_times_heads >= heads * 1024 or heads > 16:
            spt = 31
            heads = 16
            cyl_times_heads = total_sectors // spt
        if cyl_times_heads >= heads * 1024:
            spt = 63
            heads = 16
            cyl_times_heads = total_sectors // spt
    cyls = min(65535, cyl_times_heads // heads)

    ftr = bytearray(512)
    ftr[0:8] = b"conectix"
    struct.pack_into(">I", ftr, 8, 2)           # features
    struct.pack_into(">I", ftr, 12, 0x00010000) # version 1.0
    struct.pack_into(">Q", ftr, 16, 0xFFFFFFFFFFFFFFFF)  # fixed disk
    struct.pack_into(">I", ftr, 24, 0)          # timestamp
    ftr[28:32] = b"vpc "
    struct.pack_into(">I", ftr, 32, 0x00050000)
    ftr[36:40] = b"Wi2k"
    struct.pack_into(">Q", ftr, 40, size_bytes)
    struct.pack_into(">Q", ftr, 48, size_bytes)
    struct.pack_into(">HBB", ftr, 56, cyls, heads, spt)
    struct.pack_into(">I", ftr, 60, 2)          # disk type: Fixed
    ftr[68:84] = hashlib.md5(f"exowin3x-{size_bytes}".encode()).digest()
    csum = (~sum(ftr)) & 0xFFFFFFFF
    struct.pack_into(">I", ftr, 64, csum)
    return bytes(ftr)


def init_streaming_fat32_vhd(vhd_path: Path, size_mb: int, boot_stage: Path, label: str = "EXOWIN3X") -> None:
    """Create & format an unfinalized FAT32 raw VHD image (without footer yet) and install base boot/OS files."""
    part_offset = 1048576
    raw_size = size_mb * 1024 * 1024
    part_sectors = (raw_size - part_offset) // 512

    if vhd_path.exists():
        vhd_path.unlink()
    with open(vhd_path, "wb") as f:
        f.truncate(raw_size)
        mbr = bytearray((DOS71_BASE / "mbr.bin").read_bytes())
        mbr[446:510] = b"\x00" * 64
        struct.pack_into("<BBBBBBBBII", mbr, 446, 0x80, 0x20, 0x21, 0x00, 0x0C, 0xFE, 0xFF, 0xFF, 2048, part_sectors)
        mbr[510:512] = b"\x55\xAA"
        f.seek(0)
        f.write(mbr)

    img_spec = f"{vhd_path}@@{part_offset}"
    subprocess.check_call([
        MFORMAT, "-i", img_spec, "-F", "-v", label,
        "-T", str(part_sectors), "-h", "255", "-s", "63", "-H", "2048", "::"
    ], stdout=subprocess.DEVNULL)

    vbr0_src = (DOS71_BASE / "vbr0.bin").read_bytes()
    vbr2_src = (DOS71_BASE / "vbr2.bin").read_bytes()
    with open(vhd_path, "r+b") as f:
        f.seek(part_offset)
        cur_vbr0 = bytearray(f.read(512))
        cur_vbr0[0:3] = vbr0_src[0:3]
        cur_vbr0[90:512] = vbr0_src[90:512]
        f.seek(part_offset)
        f.write(cur_vbr0)
        f.seek(part_offset + 1024)
        f.write(vbr2_src)
        bk = struct.unpack_from("<H", cur_vbr0, 50)[0]
        if bk:
            f.seek(part_offset + bk * 512)
            f.write(cur_vbr0)
            f.seek(part_offset + (bk + 2) * 512)
            f.write(vbr2_src)

    for sysf in ("IO.SYS", "MSDOS.SYS", "COMMAND.COM"):
        sp = boot_stage / sysf
        if sp.exists():
            subprocess.check_call([MCOPY, "-i", img_spec, "-o", str(sp), f"::/{sysf}"], stdout=subprocess.DEVNULL)
    subprocess.run([MATTRIB, "-i", img_spec, "+r", "+s", "+h", "::/IO.SYS"], check=False, stdout=subprocess.DEVNULL)
    subprocess.run([MATTRIB, "-i", img_spec, "+r", "+s", "+h", "::/MSDOS.SYS"], check=False, stdout=subprocess.DEVNULL)

    items = [str(p) for p in sorted(boot_stage.iterdir()) if p.name.upper() not in ("IO.SYS", "MSDOS.SYS", "COMMAND.COM")]
    if items:
        subprocess.check_call([MCOPY, "-i", img_spec, "-s", "-o", "-n", "-m", *items, "::/"], stdout=subprocess.DEVNULL)
    fix_fat32_fsinfo(vhd_path, part_offset)


def finalize_streaming_fat32_vhd(vhd_path: Path, size_mb: int) -> None:
    """Update FAT32 FSInfo and write/refresh the 512-byte Connectix fixed-VHD footer."""
    part_offset = 1048576
    raw_size = size_mb * 1024 * 1024
    # Strip any existing footer before updating FSInfo
    with open(vhd_path, "r+b") as f:
        f.seek(0, os.SEEK_END)
        cur_sz = f.tell()
        if cur_sz == raw_size + 512:
            f.truncate(raw_size)
    fix_fat32_fsinfo(vhd_path, part_offset)
    with open(vhd_path, "ab") as f:
        f.write(make_vhd_footer(raw_size))


def _extract_boot_hdd_img(
    img_path: Path,
    game_w3x_dir: Path,
    winini_dir: Path,
    win_dir: Path,
    win_delta_dir: Path | None,
    win_files_seen: dict[str, int],
    game_top_dirs: set[str],
    game_grp_items: list[tuple[str, str, str]],
) -> tuple[str, str]:
    """Extract a bootable DOSBox `imgmount c <i*.img>` FAT partition into staging.

    Returns (raw_system_ini, internal_autoexec_block).
    """
    import tempfile
    raw_system_ini = ""
    internal_autoexec = ""
    offset = _detect_fat_partition_offset(img_path)
    spec = f"{img_path}@@{offset}" if offset else str(img_path)
    skip_img_tops = {"dos", "drivers", "sb16"}
    skip_img_files = {
        "io.sys", "msdos.sys", "command.com", "config.sys", "autoexec.bat",
        "wina20.386", "mscdex.exe", "vide-cdd.sys", "dblspace.bin", "drvspace.bin",
    }
    with tempfile.TemporaryDirectory(prefix="w3x_hddimg_") as td:
        td_p = Path(td)
        subprocess.run([MCOPY, "-i", spec, "-s", "-n", "::/", str(td_p)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)
        for p in sorted(td_p.rglob("*")):
            rel = p.relative_to(td_p)
            parts = list(rel.parts)
            if not parts:
                continue
            top = parts[0]
            top_low = top.lower()
            if p.is_dir():
                if top_low not in skip_img_tops and top_low != "windows":
                    (game_w3x_dir / rel).mkdir(parents=True, exist_ok=True)
                continue
            fname_low = parts[-1].lower()
            if len(parts) == 1:
                if fname_low == "autoexec.bat":
                    internal_autoexec = _extract_hdd_img_autoexec_commands(p.read_text(encoding="latin1", errors="ignore"))
                    continue
                if fname_low in skip_img_files:
                    continue
            if top_low in skip_img_tops:
                continue
            if top_low == "windows":
                sub_rel = "/".join(parts[1:])
                sub_low = sub_rel.lower()
                if len(parts) == 2 and fname_low.endswith(".grp"):
                    if fname_low not in SYSTEM_GRP_FILES:
                        game_grp_items.extend(parse_win31_grp_items(p.read_bytes()))
                if len(parts) == 2 and (fname_low.endswith(".ini") or fname_low == "reg.dat"):
                    data = p.read_bytes()
                    if fname_low == "system.ini":
                        raw_system_ini = data.decode("latin1", errors="ignore")
                    else:
                        (winini_dir / parts[-1].upper()).write_bytes(data)
                    continue
                if len(parts) == 2 and Path(fname_low).suffix in (".dll", ".drv", ".qtc", ".vbx", ".386") and f"system/{fname_low}" in win_files_seen:
                    continue
                if sub_low in WINDOWS_BLOCKED_MERGE_FILES:
                    continue
                if len(parts) == 2 and (Path(fname_low).suffix in WINDOWS_ROOT_JUNK_EXTS or fname_low.startswith("~") or fname_low in WINDOWS_ROOT_JUNK_EXES):
                    continue
                if len(parts) >= 2 and (parts[1].startswith("~") or parts[1].upper().startswith("_ISTMP")):
                    continue
                # Route per-game non-core .GRP files into C:\WINDOWS\GROUPS\ to prevent C:\WINDOWS\ root bloat
                if len(parts) == 2 and fname_low.endswith(".grp") and fname_low not in SYSTEM_GRP_FILES:
                    parts = [parts[0], "GROUPS", parts[1]]
                    sub_rel = "/".join(parts[1:])
                    sub_low = sub_rel.lower()
                p_sz = p.stat().st_size
                should_write = (sub_low not in win_files_seen) or (sub_low in SYSTEM_REDIST_UPGRADE_ALLOW and p_sz > win_files_seen.get(sub_low, 0))
                if should_write:
                    dst = win_dir / Path(*parts[1:])
                    dst.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(p, dst)
                    if win_delta_dir is not None:
                        ddst = win_delta_dir / Path(*parts[1:])
                        ddst.parent.mkdir(parents=True, exist_ok=True)
                        shutil.copy2(p, ddst)
                    win_files_seen[sub_low] = p_sz
                continue
            if len(parts) > 1 and top_low not in SYSTEM_PROTECTED_ROOTS:
                game_top_dirs.add(top)
            dst = game_w3x_dir / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(p, dst)
    return raw_system_ini, internal_autoexec


def create_fat32_vhd(vhd_path: Path, size_mb: int, stage_root: Path, label: str = "EXOWIN3X") -> None:
    part_offset = 1048576  # 1 MiB (sector 2048)
    raw_size = size_mb * 1024 * 1024
    part_sectors = (raw_size - part_offset) // 512

    if vhd_path.exists():
        vhd_path.unlink()
    with open(vhd_path, "wb") as f:
        f.truncate(raw_size)
        # Write MBR with FAT32 LBA partition 1 @ sector 2048
        mbr = bytearray((DOS71_BASE / "mbr.bin").read_bytes())
        mbr[446:510] = b"\x00" * 64
        # Active=0x80, CHS start=0/32/33, type=0x0C (FAT32 LBA), CHS end=FE/FF/FF
        struct.pack_into("<BBBBBBBBII", mbr, 446, 0x80, 0x20, 0x21, 0x00, 0x0C, 0xFE, 0xFF, 0xFF, 2048, part_sectors)
        mbr[510:512] = b"\x55\xAA"
        f.seek(0)
        f.write(mbr)

    img_spec = f"{vhd_path}@@{part_offset}"
    # Format FAT32 partition
    subprocess.check_call([
        MFORMAT, "-i", img_spec, "-F", "-v", label,
        "-T", str(part_sectors), "-h", "255", "-s", "63", "-H", "2048", "::"
    ], stdout=subprocess.DEVNULL)

    # Splice real MS-DOS 7.1 VBR boot code (sectors 0 and 2, keeping mformat's BPB bytes 0..89!)
    vbr0_src = (DOS71_BASE / "vbr0.bin").read_bytes()
    vbr2_src = (DOS71_BASE / "vbr2.bin").read_bytes()
    with open(vhd_path, "r+b") as f:
        f.seek(part_offset)
        cur_vbr0 = bytearray(f.read(512))
        cur_vbr0[0:3] = vbr0_src[0:3]
        cur_vbr0[90:512] = vbr0_src[90:512]
        f.seek(part_offset)
        f.write(cur_vbr0)
        f.seek(part_offset + 1024)
        f.write(vbr2_src)
        # Also mirror into backup boot sector (sector 6 and 8)
        bk = struct.unpack_from("<H", cur_vbr0, 50)[0]
        if bk:
            f.seek(part_offset + bk * 512)
            f.write(cur_vbr0)
            f.seek(part_offset + (bk + 2) * 512)
            f.write(vbr2_src)

    # Copy IO.SYS, MSDOS.SYS, COMMAND.COM FIRST so MS-DOS 7.1 boot finds IO.SYS at root start
    for sysf in ("IO.SYS", "MSDOS.SYS", "COMMAND.COM"):
        sp = stage_root / sysf
        if sp.exists():
            subprocess.check_call([MCOPY, "-i", img_spec, "-o", str(sp), f"::/{sysf}"], stdout=subprocess.DEVNULL)
    subprocess.run([MATTRIB, "-i", img_spec, "+r", "+s", "+h", "::/IO.SYS"], check=False, stdout=subprocess.DEVNULL)
    subprocess.run([MATTRIB, "-i", img_spec, "+r", "+s", "+h", "::/MSDOS.SYS"], check=False, stdout=subprocess.DEVNULL)

    # Batch copy all remaining top-level items from stage_root
    items = [str(p) for p in sorted(stage_root.iterdir()) if p.name.upper() not in ("IO.SYS", "MSDOS.SYS", "COMMAND.COM")]
    if items:
        subprocess.check_call([MCOPY, "-i", img_spec, "-s", "-o", "-n", "-m", *items, "::/"], stdout=subprocess.DEVNULL)

    fix_fat32_fsinfo(vhd_path, part_offset)

    # Append 512-byte VHD footer
    with open(vhd_path, "ab") as f:
        f.write(make_vhd_footer(raw_size))


def write_boot_files(
    stage_root: Path,
    fullscreen_ansi: bool = True,
    overlay_delay: float = 2.0,
) -> None:
    """Install MS-DOS 7.1 + CONFIG.SYS + AUTOEXEC.BAT + SETVIDEO.BAT + MyMenu."""
    # Copy base DOS/DRIVERS/MYMENU/IO.SYS/MSDOS.SYS/COMMAND.COM
    for item in (DOS71_BASE / "root").iterdir():
        dst = stage_root / item.name
        if item.is_dir():
            if dst.exists():
                shutil.rmtree(dst)
            shutil.copytree(item, dst)
        else:
            shutil.copy2(item, dst)

    (stage_root / "TMP").mkdir(exist_ok=True)
    (stage_root / "GAMES").mkdir(exist_ok=True)
    (stage_root / "W3X").mkdir(exist_ok=True)
    (stage_root / "DOS").mkdir(exist_ok=True)
    (stage_root / "DRIVERS").mkdir(exist_ok=True)
    (stage_root / "MYMENU").mkdir(exist_ok=True)

    # Install real 16-bit FreeDOS CHOICE.EXE (standard MS-DOS CHOICE /C:123 /N /T:1,5 syntax — NOT JChoice!)
    choice_candidates: list[Path] = []
    if DOSASSETS_DIR is not None:
        choice_candidates.append(DOSASSETS_DIR / "freedos" / "FDOS" / "BIN" / "CHOICE.EXE")
    choice_candidates.extend([
        CONVERTER_ROOT.parent / "dosassets" / "freedos" / "FDOS" / "BIN" / "CHOICE.EXE",
        CONVERTER_ROOT.parent / "dosforge" / "dosassets" / "freedos" / "FDOS" / "BIN" / "CHOICE.EXE",
        Path.home() / ".exodos-toolkit" / "dosassets" / "freedos" / "FDOS" / "BIN" / "CHOICE.EXE",
        Path.home() / "Projects" / "dosforge" / "dosassets" / "freedos" / "FDOS" / "BIN" / "CHOICE.EXE",
    ])
    for fd_choice in choice_candidates:
        if fd_choice.is_file():
            shutil.copy2(fd_choice, stage_root / "DOS" / "CHOICE.EXE")
            break
    subst_exe = CONVERTER_ROOT / "data" / "native" / "hw" / "SUBST.EXE"
    if subst_exe.is_file():
        shutil.copy2(subst_exe, stage_root / "DOS" / "SUBST.EXE")
    # Ensure IMGTRY.BAT uses bracket syntax so quoted CD paths with spaces work cleanly
    imgtry_src = CONVERTER_ROOT / "data" / "mister" / "IMGTRY.BAT"
    if imgtry_src.is_file():
        shutil.copy2(imgtry_src, stage_root / "DRIVERS" / "IMGTRY.BAT")
    drv_imgtry = stage_root / "DRIVERS" / "IMGTRY.BAT"
    mm_imgtry = stage_root / "MYMENU" / "utils" / "IMGTRY.BAT"
    if drv_imgtry.exists() and mm_imgtry.parent.is_dir():
        shutil.copy2(drv_imgtry, mm_imgtry)

    # Ensure MSDOS.SYS boots DOS cleanly (BootGUI=0)
    (stage_root / "MSDOS.SYS").write_bytes(
        b"[Options]\r\nBootGUI=0\r\nLogo=0\r\nBootMulti=0\r\n"
        + b";xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx\r\n" * 18
    )

    # CONFIG.SYS: default EXTENDED (HIMEM + VIDE-CDD.SYS, NO EMM386 conflict with Win3.1 WIN /3!)
    # Note: VIDE-CDD.SYS properly converts Red Book MSF SEEK (0x83) to ATAPI LBA for 0x2B SEEK (10),
    # whereas XCDROM.SYS v2.2 sends raw MSF bytes in 0x2B causing ILLEGAL REQUEST (0x05/0x21)!
    cd_sys = "C:\\DRIVERS\\VIDE-CDD.SYS" if (stage_root / "DRIVERS" / "VIDE-CDD.SYS").exists() else "C:\\DRIVERS\\XCDROM.SYS"
    config_sys = f"""REM eXoWin3x MiSTer z486 Pack - MS-DOS 7.1 (W3XSTART patched for WIN /3)
[MENU]
MENUDEFAULT=WIN3X,1
MENUITEM=WIN3X,Windows 3.1 (HIMEM + CD-ROM, optimal for WIN /3 S3 Accel)
MENUITEM=EMM386,EMM386 (HIMEM + EMM386 NOEMS + CD-ROM)
MENUITEM=CLEAN,CLEAN (DOS prompt, CD-ROM only)
MENUCOLOR=15,1

[WIN3X]
SET MEMMGR=WIN3X
DEVICE=C:\\DOS\\HIMEM.SYS /TESTMEM:OFF
DOS=HIGH
DEVICE=C:\\DOS\\SETVER.EXE
DEVICE={cd_sys} /D:IDE-CD
SHELL=C:\\COMMAND.COM /E:2048 /P

[EMM386]
SET MEMMGR=EMM386
DEVICE=C:\\DOS\\HIMEM.SYS /TESTMEM:OFF
DEVICE=C:\\DOS\\EMM386.EXE NOEMS X=C000-CFFF
DOS=HIGH,UMB
DEVICEHIGH=C:\\DOS\\SETVER.EXE
DEVICEHIGH={cd_sys} /D:IDE-CD
SHELL=C:\\COMMAND.COM /E:2048 /P

[CLEAN]
SET MEMMGR=CLEAN
DEVICE=C:\\DOS\\HIMEM.SYS /TESTMEM:OFF
DOS=HIGH
DEVICE=C:\\DOS\\SETVER.EXE
DEVICE={cd_sys} /D:IDE-CD
SHELL=C:\\COMMAND.COM /E:2048 /P

[COMMON]
FILES=80
BUFFERS=30
FCBS=4,0
STACKS=9,256
LASTDRIVE=Z
NUMLOCK=ON
"""
    (stage_root / "CONFIG.SYS").write_bytes(config_sys.replace("\n", "\r\n").encode("ascii"))

    # AUTOEXEC.BAT
    autoexec_bat = """@ECHO OFF
REM eXoWin3x MiSTer z486 Pack (SB16 A220 I7 D1 H5 P330 + S3 Vision864 Accel)
IF EXIST C:\\DRIVERS\\SBCTL.EXE C:\\DRIVERS\\SBCTL.EXE I7 T6 >NUL
SET SOUND=C:\\SB16
SET BLASTER=A220 I7 D1 H5 P330 T6
SET MIDI=SYNTH:1 MAP:E
SET TEMP=C:\\TMP
SET TMP=C:\\TMP
PATH=C:\\;C:\\WINDOWS;C:\\DOS;C:\\DRIVERS;C:\\DRIVERS\\HW;C:\\MYMENU;C:\\MYMENU\\UTILS
PROMPT $P$G
IF EXIST C:\\DRIVERS\\SHSUCDX.COM C:\\DRIVERS\\SHSUCDX.COM /D:IDE-CD /L:D /V /C
IF EXIST C:\\FAKESHAR.COM C:\\FAKESHAR.COM >NUL
IF EXIST C:\\DRIVERS\\CUTEPACK\\CTMOUSE.EXE C:\\DRIVERS\\CUTEPACK\\CTMOUSE.EXE >NUL
IF "%CONFIG%"=="CLEAN" GOTO END
IF EXIST C:\\MYMENU\\UTILS\\DOSLFNM.COM C:\\MYMENU\\UTILS\\DOSLFNM.COM >NUL
CLS
IF EXIST C:\\RUNMENU.BAT CALL C:\\RUNMENU.BAT
:END
"""
    (stage_root / "AUTOEXEC.BAT").write_bytes(autoexec_bat.replace("\n", "\r\n").encode("ascii"))

    # RUNMENU.BAT
    (stage_root / "RUNMENU.BAT").write_bytes(
        b"@ECHO OFF\r\n:LOOP\r\nC:\r\nCD \\MYMENU\r\n"
        b"IF EXIST C:\\MYMENU\\MENU.BAT CALL C:\\MYMENU\\MENU.BAT\r\n"
        b"IF NOT EXIST C:\\MYMENU\\MENU.BAT IF EXIST C:\\MYMENU\\MYMENU.EXE C:\\MYMENU\\MYMENU.EXE C:\\GAMES\r\n"
        b"GOTO LOOP\r\n"
    )

    # SETVIDEO.BAT: switch active Windows 3.1 display driver between S3 (MiSTer S3 core) and VBE (generic)
    setvideo = """@ECHO OFF
IF /I "%1"=="VBE" GOTO USEVBE
IF /I "%1"=="S3" GOTO USES3
ECHO Usage: SETVIDEO S3   (MiSTer z486 Win3x S3 Vision864 Accelerated Core - default)
ECHO        SETVIDEO VBE  (Generic VESA VBESVGA driver for non-S3 cores / QEMU)
IF EXIST C:\\W3X\\USE_VBE.FLG ECHO Current mode: VBE (VBESVGA.DRV)
IF NOT EXIST C:\\W3X\\USE_VBE.FLG ECHO Current mode: S3 (S3VSND.DRV + fastmmio)
GOTO END
:USEVBE
ECHO VBE > C:\\W3X\\USE_VBE.FLG
ECHO Switched to VBESVGA.DRV (640x480x256 VESA).
GOTO END
:USES3
IF EXIST C:\\W3X\\USE_VBE.FLG DEL C:\\W3X\\USE_VBE.FLG
ECHO Switched to S3VSND.DRV (S3 Vision864 8514/A Hardware Accelerated).
:END
"""
    (stage_root / "SETVIDEO.BAT").write_bytes(setvideo.replace("\n", "\r\n").encode("ascii"))

    # Always install the latest compiled MYMENU.EXE (Fullscreen Showcase + floating quick menu + Tab/Y README2 swap)
    latest_mymenu = CONVERTER_ROOT.parent / "MyMenu" / "MYMENU.EXE"
    distro_zip = CONVERTER_ROOT / "data" / "mister" / "distro.zip"
    if latest_mymenu.is_file():
        shutil.copy2(latest_mymenu, stage_root / "MYMENU" / "MYMENU.EXE")
    elif distro_zip.is_file():
        with zipfile.ZipFile(distro_zip) as dz:
            for member in dz.namelist():
                if member.lower() == "mymenu/mymenu.exe":
                    (stage_root / "MYMENU" / "MYMENU.EXE").write_bytes(dz.read(member))
                    break

    # Configure MyMenu (exact T/F boolean + decimal seconds syntax parsed by MYMAIN.PAS)
    mymenu_ini = stage_root / "MYMENU" / "MYMENU.INI"
    if mymenu_ini.exists():
        ini_txt = mymenu_ini.read_text(encoding="latin1", errors="ignore")
        fs_val = "T" if fullscreen_ansi else "F"
        delay_str = f"{max(0.5, float(overlay_delay or 2.0)):g}"
        if re.search(r"(?im)^\s*FULLSCREENANSI\s*=", ini_txt):
            ini_txt = re.sub(r"(?im)^\s*FULLSCREENANSI\s*=.*$", f"FULLSCREENANSI={fs_val}", ini_txt)
        else:
            ini_txt += f"\r\nFULLSCREENANSI={fs_val}\r\n"
        if re.search(r"(?im)^\s*OVERLAYDELAY\s*=", ini_txt):
            ini_txt = re.sub(r"(?im)^\s*OVERLAYDELAY\s*=.*$", f"OVERLAYDELAY={delay_str}", ini_txt)
        else:
            ini_txt += f"OVERLAYDELAY={delay_str}\r\n"
        if re.search(r"(?im)^\s*README\s*=", ini_txt):
            ini_txt = re.sub(r"(?im)^\s*README\s*=.*$", "README=README.ANS", ini_txt)
        else:
            ini_txt += "README=README.ANS\r\n"
        mymenu_ini.write_bytes(ini_txt.replace("\r\n", "\n").replace("\n", "\r\n").encode("latin1"))


def build_pack(
    games: list[dict],
    pack_name: str,
    out_dir: Path,
    stage_dir: Path,
    generate_ansi: bool = True,
    resume: bool = False,
    art_dir: Path | None = None,
    xml_path: Path | None = None,
    win_seed: Path | None = None,
    sb16_seed: Path | None = None,
    stream_vhd_mb: int = 0,
    batch_size: int = 40,
    fullscreen_ansi: bool = False,
    overlay_delay: float = 2.0,
    preview_style: str = "art",
) -> Path:
    _refresh_mtools()
    out_dir.mkdir(parents=True, exist_ok=True)
    cd_out_root = out_dir / "cd"
    cd_out_root.mkdir(parents=True, exist_ok=True)
    floppy_out_root = out_dir / "floppy"
    floppy_out_root.mkdir(parents=True, exist_ok=True)

    streaming = stream_vhd_mb > 0
    vhd_path = out_dir / f"{pack_name}.vhd"
    progress_path = out_dir / f"{pack_name}_progress.json"

    if stage_dir.exists() and not resume:
        shutil.rmtree(stage_dir)
    stage_dir.mkdir(parents=True, exist_ok=True)

    win_dir = stage_dir / "WINDOWS"
    win_dir.mkdir(exist_ok=True)
    sb16_dir = stage_dir / "SB16"
    sb16_dir.mkdir(exist_ok=True)

    # Load previous progress when resuming a streaming VHD build
    done_short83: dict[str, dict] = {}
    if streaming and resume and progress_path.exists() and vhd_path.exists():
        saved_prog = json.loads(progress_path.read_text())
        for item in saved_prog.get("manifest", []):
            done_short83[item["short83"]] = item
        # Strip footer if previously finalized so mcopy can append safely
        raw_sz = stream_vhd_mb * 1024 * 1024
        with open(vhd_path, "r+b") as vf:
            vf.seek(0, os.SEEK_END)
            if vf.tell() == raw_sz + 512:
                vf.truncate(raw_sz)
        print(f"Resuming streaming VHD build: {len(done_short83)}/{len(games)} titles already committed to {vhd_path.name}", flush=True)
    else:
        write_boot_files(stage_dir, fullscreen_ansi=fullscreen_ansi, overlay_delay=overlay_delay)
        # Seed verified golden C:\WINDOWS\ and C:\SB16\ so Win32s 1.30c / OLE 2.03 / S3 / VFW / QT are never downgraded
        if win_seed is not None and win_seed.is_dir():
            shutil.copytree(win_seed, win_dir, dirs_exist_ok=True)
        if sb16_seed is not None and sb16_seed.is_dir():
            shutil.copytree(sb16_seed, sb16_dir, dirs_exist_ok=True)
        win_sys = win_dir / "SYSTEM"
        win_sys.mkdir(parents=True, exist_ok=True)
        if VBESVGA_DIR.is_dir():
            for fn in ("VBESVGA.DRV", "VDDVBE.386", "VBEVMDIB.3GR"):
                src_vbe = VBESVGA_DIR / fn
                if src_vbe.is_file():
                    shutil.copy2(src_vbe, win_sys / fn)
        # Pin S3VSND.DRV and VBESVGA.DRV mtimes to 2026-12-18 (MS-DOS FAT date 0x5D92)
        # so Microsoft WING.DLL's FAT-date driver hash ALWAYS matches WING_PRECALC_ENTRIES
        # regardless of what calendar day a pack is built!
        wing_epoch = 1797616800  # 2026-12-18 12:00:00 -> FAT date 0x5D92
        for drv_name in ("S3VSND.DRV", "VBESVGA.DRV"):
            dp = win_sys / drv_name
            if dp.exists():
                os.utime(dp, (wing_epoch, wing_epoch))

    # Track merged WINDOWS files (lowercase rel -> size) so we build the union cleanly
    win_files_seen: dict[str, int] = {}
    for p in win_dir.rglob("*"):
        if p.is_file():
            win_files_seen[p.relative_to(win_dir).as_posix().lower()] = p.stat().st_size
    if streaming and resume and progress_path.exists():
        for k, v in json.loads(progress_path.read_text()).get("win_files_seen", {}).items():
            win_files_seen.setdefault(k, v)

    sb16_copied = any(sb16_dir.rglob("*"))
    have_runexit = (stage_dir / "RUNEXIT.EXE").exists() or (win_dir / "RUNEXIT.EXE").exists()
    have_fakeshar = (stage_dir / "FAKESHAR.COM").exists()

    if streaming and not done_short83:
        print(f"Initializing {stream_vhd_mb} MB streaming FAT32 VHD -> {vhd_path} ...", flush=True)
        init_streaming_fat32_vhd(vhd_path, stream_vhd_mb, stage_dir, label=pack_name[:11].upper())

    used_short83: set[str] = set()
    manifest_by_s83: dict[str, dict] = dict(done_short83)

    prepared: list[tuple[int, dict, str, str]] = []
    for idx, g in enumerate(games, 1):
        s83 = make_83_dir(g["short_dir"], used_short83)
        disp = sanitize_display_dir(g["title"], g.get("year", ""))
        prepared.append((idx, g, s83, disp))

    zip_cache = stage_dir.parent / "_zip_prefetch"
    zip_cache.mkdir(parents=True, exist_ok=True)

    def _prefetch_one(src: Path, dst: Path, skip: bool) -> Path | None:
        if skip:
            return None
        if dst.exists() and dst.stat().st_size == src.stat().st_size:
            return dst
        tmp = dst.with_suffix(".part")
        shutil.copyfile(src, tmp)
        tmp.replace(dst)
        return dst

    # Preload ANSI metadata & image index once for fast per-batch generation
    ansi_ctx = _init_win3x_ansi_context(art_dir=art_dir, xml_path=xml_path) if generate_ansi else None

    prefetch_ex = ThreadPoolExecutor(max_workers=4)
    prefetch_futs: dict[int, Any] = {}
    WINDOW = 6

    def _should_skip(s83j: str) -> bool:
        if streaming and s83j in done_short83:
            return True
        if not streaming and resume and (stage_dir / "W3X" / s83j / ".staged_ok").exists():
            return True
        return False

    for j in range(min(WINDOW, len(prepared))):
        _, gj, s83j, _ = prepared[j]
        prefetch_futs[j] = prefetch_ex.submit(_prefetch_one, ZIPS_DIR / gj["zip_name"], zip_cache / f"{s83j}.zip", _should_skip(s83j))

    batch_manifest: list[dict] = []
    batch_win_delta = stage_dir / "_WIN_DELTA"
    batch_root_delta = stage_dir / "_ROOT_DELTA"
    flush_ex = ThreadPoolExecutor(max_workers=1) if streaming else None
    pending_flush_fut: Any = None
    batch_seq = 0
    if streaming:
        shutil.rmtree(batch_win_delta, ignore_errors=True)
        shutil.rmtree(batch_root_delta, ignore_errors=True)
        batch_win_delta.mkdir(parents=True, exist_ok=True)
        batch_root_delta.mkdir(parents=True, exist_ok=True)

    def _run_flush_job(
        cur_batch: list[dict],
        f_win_delta: Path,
        f_root_delta: Path,
        win_seen_snap: dict[str, int],
    ) -> None:
        img_spec = f"{vhd_path}@@1048576"
        w3x_items = [str(stage_dir / "W3X" / m["short83"]) for m in cur_batch if (stage_dir / "W3X" / m["short83"]).is_dir()]
        if w3x_items:
            subprocess.check_call([MCOPY, "-i", img_spec, "-s", "-o", "-n", *w3x_items, "::/W3X/"], stdout=subprocess.DEVNULL)
        game_items = [str(stage_dir / "GAMES" / m["display_dir"]) for m in cur_batch if (stage_dir / "GAMES" / m["display_dir"]).is_dir()]
        if game_items:
            subprocess.check_call([MCOPY, "-i", img_spec, "-s", "-o", "-n", *game_items, "::/GAMES/"], stdout=subprocess.DEVNULL)
        win_delta_items = [str(p) for p in sorted(f_win_delta.iterdir())] if f_win_delta.is_dir() else []
        if win_delta_items:
            subprocess.check_call([MCOPY, "-i", img_spec, "-s", "-o", "-n", *win_delta_items, "::/WINDOWS/"], stdout=subprocess.DEVNULL)
        root_delta_items = [str(p) for p in sorted(f_root_delta.iterdir())] if f_root_delta.is_dir() else []
        if root_delta_items:
            subprocess.check_call([MCOPY, "-i", img_spec, "-s", "-o", "-n", *root_delta_items, "::/"], stdout=subprocess.DEVNULL)

        for m in cur_batch:
            shutil.rmtree(stage_dir / "W3X" / m["short83"], ignore_errors=True)
            shutil.rmtree(stage_dir / "GAMES" / m["display_dir"], ignore_errors=True)
            done_short83[m["short83"]] = m
        shutil.rmtree(f_win_delta, ignore_errors=True)
        shutil.rmtree(f_root_delta, ignore_errors=True)

        ordered_man = [done_short83[s83] for _, _, s83, _ in prepared if s83 in done_short83]
        progress_path.write_text(json.dumps({
            "completed": len(done_short83),
            "total": len(prepared),
            "manifest": ordered_man,
            "win_files_seen": win_seen_snap,
        }))
        (out_dir / "manifest.json").write_text(json.dumps(ordered_man, indent=2))
        print(f"  [BATCH FLUSH] Committed {len(cur_batch)} titles -> {len(done_short83)}/{len(prepared)} total on {vhd_path.name}", flush=True)

    def _flush_streaming_batch(wait_done: bool = False) -> None:
        nonlocal batch_manifest, pending_flush_fut, batch_seq
        if not streaming:
            return
        if batch_manifest:
            if generate_ansi and ansi_ctx is not None:
                _generate_win3x_ansi_cards(stage_dir / "GAMES", batch_manifest, art_dir=art_dir, xml_path=xml_path, ctx=ansi_ctx, preview_style=preview_style)
            # Ensure previous mcopy finished before launching the next one (strictly 1 VHD writer!)
            if pending_flush_fut is not None:
                pending_flush_fut.result()
                pending_flush_fut = None
            batch_seq += 1
            f_win = stage_dir / f"_WIN_DELTA_F{batch_seq}"
            f_root = stage_dir / f"_ROOT_DELTA_F{batch_seq}"
            shutil.rmtree(f_win, ignore_errors=True)
            shutil.rmtree(f_root, ignore_errors=True)
            batch_win_delta.rename(f_win)
            batch_root_delta.rename(f_root)
            batch_win_delta.mkdir(parents=True, exist_ok=True)
            batch_root_delta.mkdir(parents=True, exist_ok=True)
            cur_batch = list(batch_manifest)
            batch_manifest = []
            assert flush_ex is not None
            pending_flush_fut = flush_ex.submit(_run_flush_job, cur_batch, f_win, f_root, dict(win_files_seen))
        if wait_done and pending_flush_fut is not None:
            pending_flush_fut.result()
            pending_flush_fut = None

    for pos_i, (idx, g, short83, disp_dir) in enumerate(prepared):
        nxt_j = pos_i + WINDOW
        if nxt_j < len(prepared):
            _, gj, s83j, _ = prepared[nxt_j]
            prefetch_futs[nxt_j] = prefetch_ex.submit(_prefetch_one, ZIPS_DIR / gj["zip_name"], zip_cache / f"{s83j}.zip", _should_skip(s83j))

        if streaming and short83 in done_short83:
            _ = prefetch_futs[pos_i].result()
            continue

        title = g["title"]
        year = g.get("year", "")
        short_orig = g["short_dir"]

        conf_path = CONF_ROOT / short_orig / "dosbox.conf"
        autoexec = ""
        memsize_mb = 64
        if conf_path.exists():
            ctxt = conf_path.read_text(encoding="latin1", errors="ignore")
            pos = ctxt.lower().find("[autoexec]")
            autoexec = ctxt[pos:] if pos >= 0 else ""
            hdr = ctxt[:pos] if pos >= 0 else ctxt
            m_mem = re.search(r"(?im)^\s*memsize\s*=\s*(\d+)", hdr)
            if m_mem:
                memsize_mb = max(16, min(64, int(m_mem.group(1))))

        expected_discs = parse_imgmount_discs(autoexec)
        expected_floppies = parse_imgmount_floppies(autoexec)
        expected_hdd_img = parse_imgmount_c_hdd(autoexec)
        expected_floppy_names = {Path(f).name.lower() for f in expected_floppies}
        expected_hdd_name = Path(expected_hdd_img).name.lower() if expected_hdd_img else ""

        game_w3x_dir = stage_dir / "W3X" / short83
        game_w3x_dir.mkdir(parents=True, exist_ok=True)
        winini_dir = game_w3x_dir / "_WININI"
        winini_dir.mkdir(parents=True, exist_ok=True)
        cd_sub_name = short83.lower()
        game_cd_dir = cd_out_root / cd_sub_name
        game_floppy_dir = floppy_out_root / short83.lower()
        staged_marker = game_w3x_dir / ".staged_ok"

        extracted_discs: list[str] = []
        extracted_floppies: list[str] = []
        game_top_dirs: set[str] = set()
        raw_system_ini = ""
        game_grp_items: list[tuple[str, str, str]] = []
        hdd_img_autoexec = ""

        if not streaming and resume and staged_marker.exists():
            print(f"[{idx:4d}/{len(games)}] Reusing staged {title} ({year}) -> W3X\\{short83}", flush=True)
            _ = prefetch_futs[pos_i].result()
            meta_saved = json.loads(staged_marker.read_text())
            game_top_dirs = set(meta_saved.get("game_top_dirs", []))
            ordered_discs = list(meta_saved.get("discs", []))
            ordered_floppies = list(meta_saved.get("floppies", []))
            cd_sub_name = meta_saved.get("cd_sub_name", short83.lower())
            game_cd_dir = cd_out_root / cd_sub_name
            game_grp_items = [tuple(x) for x in meta_saved.get("grp_items", [])]
            wini_p = winini_dir / "WIN.INI"
            if wini_p.exists():
                wt = wini_p.read_text(encoding="latin1", errors="ignore")
                wini_p.write_bytes(ensure_wing_profiles(wt).encode("latin1", errors="replace"))
            s3_p = winini_dir / "SYS_S3.INI"
            if s3_p.exists():
                s3_txt = s3_p.read_text(encoding="latin1", errors="ignore")
                (winini_dir / "SYS_VBE.INI").write_bytes(patch_system_ini(s3_txt, "vbe").encode("latin1", errors="replace"))
            patch_game_run_bats(game_w3x_dir, short83, game_top_dirs)
        else:
            print(f"[{idx:4d}/{len(games)}] Staging {title} ({year}) -> W3X\\{short83} ...", flush=True)
            tmp_zip = prefetch_futs[pos_i].result()
            with zipfile.ZipFile(tmp_zip, "r") as zf:
                names = zf.namelist()
                top_prefixes = {n.split("/")[0] for n in names if "/" in n}
                strip_prefix = (next(iter(top_prefixes)) + "/") if len(top_prefixes) == 1 else ""

                # Guard against filename collision with an existing DOS CD directory of the same short83 (e.g. pirates)
                if game_cd_dir.is_dir() and expected_discs:
                    existing_sizes = {p.name.lower(): p.stat().st_size for p in game_cd_dir.iterdir() if p.is_file()}
                    for info in zf.infolist():
                        if info.is_dir():
                            continue
                        bn_low = Path(info.filename).name.lower()
                        if bn_low in existing_sizes and existing_sizes[bn_low] != info.file_size and Path(bn_low).suffix in MEDIA_EXTS:
                            cd_sub_name = f"w3x_{short83.lower()}"
                            game_cd_dir = cd_out_root / cd_sub_name
                            break

                # Pre-scan .cue FILE "..." targets inside zip so extensionless BIN files (e.g. Spider-Man) go to cd/
                cue_referenced_bins: set[str] = set()
                for info in zf.infolist():
                    if not info.is_dir() and info.filename.lower().endswith(".cue"):
                        try:
                            ct = zf.read(info).decode("latin1", errors="ignore")
                            for m_f in re.finditer(r'(?im)^\s*FILE\s+(?:"([^"]+)"|([^"\r\n]+?)\s+(?:BINARY|MOTOROLA|AIFF|WAVE|MP3)\b)', ct):
                                ref = (m_f.group(1) or m_f.group(2) or "").strip().replace("\\", "/")
                                if ref:
                                    cue_referenced_bins.add(ref.split("/")[-1].lower())
                        except Exception:
                            pass

                for info in zf.infolist():
                    rel = info.filename
                    if strip_prefix and rel.startswith(strip_prefix):
                        rel = rel[len(strip_prefix):]
                    rel = rel.strip("/")
                    if not rel:
                        continue
                    parts = rel.split("/")
                    top = parts[0]
                    top_low = top.lower()
                    if info.is_dir():
                        if top_low not in SKIP_TOP_DIRS and top_low not in ("cd", "cd1", "cd2", "cd3", "iso", "disc", "disk"):
                            d_dst = game_w3x_dir / Path(*parts)
                            d_dst.mkdir(parents=True, exist_ok=True)
                        continue
                    fname_low = parts[-1].lower()
                    ext = Path(fname_low).suffix

                    # 0. Bootable DOSBox `imgmount c <i*.img>` HDD image -> extract its FAT partition directly!
                    if expected_hdd_name and fname_low == expected_hdd_name:
                        tmp_img = zip_cache / f"{short83}_hdd.img"
                        with zf.open(info) as src_f, open(tmp_img, "wb") as dst_f:
                            shutil.copyfileobj(src_f, dst_f, length=1024 * 1024)
                        img_sys, img_ae = _extract_boot_hdd_img(
                            tmp_img, game_w3x_dir, winini_dir, win_dir,
                            batch_win_delta if streaming else None,
                            win_files_seen, game_top_dirs, game_grp_items,
                        )
                        tmp_img.unlink(missing_ok=True)
                        if img_sys:
                            raw_system_ini = img_sys
                        if img_ae:
                            hdd_img_autoexec = img_ae
                        continue

                    # 1. Floppy image referenced by `imgmount a` -> external floppy/<short83>/
                    if expected_floppy_names and (fname_low in expected_floppy_names or (ext in (".ima", ".img") and top_low in ("cd", "floppy", "floppies", "disk"))):
                        game_floppy_dir.mkdir(parents=True, exist_ok=True)
                        dst = game_floppy_dir / parts[-1]
                        if not dst.exists() or dst.stat().st_size != info.file_size:
                            with zf.open(info) as src_f, open(dst, "wb") as dst_f:
                                shutil.copyfileobj(src_f, dst_f, length=512 * 1024)
                        extracted_floppies.append(parts[-1])
                        continue

                    # 2. Grab shared root utilities once
                    if len(parts) == 1:
                        if fname_low == "runexit.exe" and not have_runexit:
                            data = zf.read(info)
                            (stage_dir / "RUNEXIT.EXE").write_bytes(data)
                            (win_dir / "RUNEXIT.EXE").write_bytes(data)
                            if streaming:
                                (batch_root_delta / "RUNEXIT.EXE").write_bytes(data)
                                (batch_win_delta / "RUNEXIT.EXE").write_bytes(data)
                            have_runexit = True
                            continue
                        if fname_low == "fakeshar.com" and not have_fakeshar:
                            data = zf.read(info)
                            (stage_dir / "FAKESHAR.COM").write_bytes(data)
                            if streaming:
                                (batch_root_delta / "FAKESHAR.COM").write_bytes(data)
                            have_fakeshar = True
                            continue
                        if fname_low in SKIP_ROOT_FILES or fname_low.endswith(".ba1"):
                            continue

                    if top_low == "sb16":
                        if not sb16_copied:
                            data = zf.read(info)
                            dst = stage_dir / Path(*parts)
                            dst.parent.mkdir(parents=True, exist_ok=True)
                            dst.write_bytes(data)
                            if streaming:
                                rdst = batch_root_delta / Path(*parts)
                                rdst.parent.mkdir(parents=True, exist_ok=True)
                                rdst.write_bytes(data)
                        continue

                    if top_low == "drivers":
                        continue

                    if top_low == "windows":
                        # Fix DOS `xcopy` directory-mistake (e.g. WINDOWS/WAVEMIX.DLL/WAVEMIX.DLL -> WINDOWS/WAVEMIX.DLL)
                        if len(parts) == 3 and parts[1].lower() == parts[2].lower():
                            parts = [parts[0], parts[2]]
                        sub_rel = "/".join(parts[1:])
                        sub_low = sub_rel.lower()
                        if len(parts) == 2 and fname_low.endswith(".grp"):
                            if fname_low not in SYSTEM_GRP_FILES:
                                game_grp_items.extend(parse_win31_grp_items(zf.read(info)))
                        if len(parts) == 2 and (fname_low.endswith(".ini") or fname_low == "reg.dat"):
                            data = zf.read(info)
                            if fname_low == "system.ini":
                                raw_system_ini = data.decode("latin1", errors="ignore")
                            else:
                                (winini_dir / parts[-1].upper()).write_bytes(data)
                            continue
                        # Never drop a duplicate DLL/DRV/QTC/VBX/386 into C:\WINDOWS\ root when C:\WINDOWS\SYSTEM\
                        # already has it (prevents old QuickTime 1.1 / CTL3DV2 / VER.DLL from shadowing SYSTEM\)!
                        if len(parts) == 2 and ext in (".dll", ".drv", ".qtc", ".vbx", ".386") and f"system/{fname_low}" in win_files_seen:
                            continue
                        if sub_low in WINDOWS_BLOCKED_MERGE_FILES:
                            continue
                        if len(parts) == 2 and (ext in WINDOWS_ROOT_JUNK_EXTS or fname_low.startswith("~") or fname_low in WINDOWS_ROOT_JUNK_EXES):
                            continue
                        if len(parts) >= 2 and (parts[1].startswith("~") or parts[1].upper().startswith("_ISTMP")):
                            continue
                        # Route per-game non-core .GRP files into C:\WINDOWS\GROUPS\ to prevent C:\WINDOWS\ root bloat
                        if len(parts) == 2 and fname_low.endswith(".grp") and fname_low not in SYSTEM_GRP_FILES:
                            parts = [parts[0], "GROUPS", parts[1]]
                            sub_rel = "/".join(parts[1:])
                            sub_low = sub_rel.lower()
                        should_write = (sub_low not in win_files_seen) or (sub_low in SYSTEM_REDIST_UPGRADE_ALLOW and info.file_size > win_files_seen.get(sub_low, 0))
                        if should_write:
                            data = zf.read(info)
                            dst = win_dir / Path(*parts[1:])
                            # Guard against malformed zip entries where a parent path already exists as a file
                            if any(p.is_file() for p in dst.parents if p != win_dir and win_dir in p.parents):
                                continue
                            dst.parent.mkdir(parents=True, exist_ok=True)
                            if dst.is_dir():
                                continue
                            dst.write_bytes(data)
                            if streaming:
                                ddst = batch_win_delta / Path(*parts[1:])
                                if not any(p.is_file() for p in ddst.parents if p != batch_win_delta and batch_win_delta in p.parents):
                                    ddst.parent.mkdir(parents=True, exist_ok=True)
                                    if not ddst.is_dir():
                                        ddst.write_bytes(data)
                            win_files_seen[sub_low] = info.file_size
                        continue

                    # CD media images -> external <pack_dir>/cd/<cd_sub_name>/
                    is_cd_image = (
                        ext in (".cue", ".iso", ".ccd", ".sub", ".mds", ".mdf", ".chd")
                        or fname_low in cue_referenced_bins
                        or (ext in (".bin", ".img") and (bool(expected_discs) or info.file_size > 10 * 1024 * 1024))
                    )
                    if is_cd_image and (top_low in ("cd", "cd1", "cd2", "cd3", "iso", "disc", "disk") or info.file_size > 10 * 1024 * 1024 or ext in (".cue", ".iso", ".ccd") or fname_low in cue_referenced_bins):
                        game_cd_dir.mkdir(parents=True, exist_ok=True)
                        dst = game_cd_dir / parts[-1]
                        if not dst.exists() or dst.stat().st_size != info.file_size:
                            with zf.open(info) as src_f, open(dst, "wb") as dst_f:
                                shutil.copyfileobj(src_f, dst_f, length=1024 * 1024)
                        if ext in (".cue", ".iso", ".ccd"):
                            extracted_discs.append(parts[-1])
                        continue

                    # Skip stale game-local QT 1.1 / VfW 1.0 DLL duplicates that are smaller than C:\WINDOWS\SYSTEM\
                    # (prevents "Call to Undefined Dynalink" when paired with SYSTEM\MCIQTW.DRV 2.1 or MCIAVI.DRV 1.1e)
                    if fname_low in STALE_LOCAL_MULTIMEDIA_DLLS:
                        sys_sz = win_files_seen.get(f"system/{fname_low}", 0)
                        if sys_sz > 0 and info.file_size < sys_sz:
                            continue

                    if len(parts) > 1 and top_low not in SYSTEM_PROTECTED_ROOTS:
                        game_top_dirs.add(top)
                    safe_parts = [re.sub(r'[:*?"<>|]', "_", p).rstrip(" .") or "_" for p in parts]
                    dst = game_w3x_dir / Path(*safe_parts)
                    dst.parent.mkdir(parents=True, exist_ok=True)
                    with zf.open(info) as src_f, open(dst, "wb") as dst_f:
                        shutil.copyfileobj(src_f, dst_f, length=512 * 1024)

            tmp_zip.unlink(missing_ok=True)
            if not sb16_copied and any(sb16_dir.rglob("*")):
                sb16_copied = True

            ordered_discs: list[str] = []
            if game_cd_dir.exists() and (expected_discs or extracted_discs):
                for cf in game_cd_dir.glob("*.cue"):
                    fix_cue_file(cf, game_cd_dir)
                for cf in game_cd_dir.glob("*.CUE"):
                    fix_cue_file(cf, game_cd_dir)
                avail = {p.name.lower(): p.name for p in game_cd_dir.iterdir() if p.is_file()}
                for ed in expected_discs:
                    bn = Path(ed).name.lower()
                    if bn in avail and avail[bn] not in ordered_discs:
                        ordered_discs.append(avail[bn])
                for d in sorted(extracted_discs):
                    if d not in ordered_discs:
                        ordered_discs.append(d)

            ordered_floppies: list[str] = []
            if game_floppy_dir.exists() and (expected_floppies or extracted_floppies):
                avail_f = {p.name.lower(): p.name for p in game_floppy_dir.iterdir() if p.is_file()}
                for ef in expected_floppies:
                    bn = Path(ef).name.lower()
                    if bn in avail_f and avail_f[bn] not in ordered_floppies:
                        ordered_floppies.append(avail_f[bn])
                for fl in sorted(extracted_floppies):
                    if fl not in ordered_floppies:
                        ordered_floppies.append(fl)

            # Rewrite C:\<topdir> paths in all per-game _WININI\*.INI files (preserve CRLF!)
            for ini_p in winini_dir.glob("*.INI"):
                raw = ini_p.read_bytes()
                if b"\x00" not in raw[:512]:
                    txt = raw.decode("latin1", errors="ignore")
                    rew = rewrite_ini_and_paths(txt, short83, game_top_dirs)
                    if ini_p.name.upper() == "PROGMAN.INI":
                        # Point non-core per-game .GRP entries to C:\WINDOWS\GROUPS\
                        def _grp_sub(m: re.Match) -> str:
                            bn = m.group(1)
                            if bn.lower() in SYSTEM_GRP_FILES:
                                return m.group(0)
                            return f"C:\\WINDOWS\\GROUPS\\{bn}"
                        rew = re.sub(r"(?i)C:\\WINDOWS\\([A-Za-z0-9_~-]+\.GRP)", _grp_sub, rew)
                    if ini_p.name.upper() == "WIN.INI":
                        rew = ensure_wing_profiles(rew)
                    else:
                        rew = rew.replace("\r\n", "\n").replace("\r", "\n").replace("\n", "\r\n")
                    ini_p.write_bytes(rew.encode("latin1", errors="replace"))

            sys_rew = rewrite_ini_and_paths(raw_system_ini, short83, game_top_dirs)
            # When using a direct launch override (e.g. PLAY.W16 / MTPLAY16.EXE), reset custom shell=
            # (shell=liam.exe / shell=princess.exe / shell=treasure.exe) to progman.exe so Windows doesn't
            # launch the stub/launcher simultaneously with the direct executable.
            if short83 in BARE_WIN_DIRECT_OVERRIDES:
                sys_rew = re.sub(r"(?im)^\s*shell\s*=.*$", "shell=progman.exe", sys_rew)
            (winini_dir / "SYS_S3.INI").write_bytes(patch_system_ini(sys_rew, "s3", memsize_mb=memsize_mb).encode("latin1", errors="replace"))
            (winini_dir / "SYS_VBE.INI").write_bytes(patch_system_ini(sys_rew, "vbe", memsize_mb=memsize_mb).encode("latin1", errors="replace"))

            if idx == 1 and not (win_dir / "SYSTEM.INI").exists():
                shutil.copy2(winini_dir / "SYS_S3.INI", win_dir / "SYSTEM.INI")
                if (winini_dir / "WIN.INI").exists():
                    shutil.copy2(winini_dir / "WIN.INI", win_dir / "WIN.INI")

            patch_game_run_bats(game_w3x_dir, short83, game_top_dirs)

            if not streaming:
                staged_marker.write_text(json.dumps({
                    "game_top_dirs": sorted(game_top_dirs),
                    "discs": ordered_discs,
                    "floppies": ordered_floppies,
                    "cd_sub_name": cd_sub_name,
                    "grp_items": game_grp_items,
                }))

        if (stage_dir / "RUNEXIT.EXE").exists() and not (win_dir / "RUNEXIT.EXE").exists():
            shutil.copy2(stage_dir / "RUNEXIT.EXE", win_dir / "RUNEXIT.EXE")

        effective_autoexec = hdd_img_autoexec if hdd_img_autoexec else autoexec
        menu_dir = stage_dir / "GAMES" / disp_dir
        menu_dir.mkdir(parents=True, exist_ok=True)
        start_bat, cmd_summary = convert_dosbox_autoexec_to_bat(
            effective_autoexec, short83, game_w3x_dir, ordered_discs, game_top_dirs,
            cd_dir=game_cd_dir, grp_items=game_grp_items,
            floppy_rel_paths=ordered_floppies, cd_mount_subdir=cd_sub_name,
        )
        (menu_dir / "1_Start.bat").write_bytes(start_bat.encode("cp437", errors="replace"))
        (game_w3x_dir / "START.BAT").write_bytes(start_bat.encode("cp437", errors="replace"))
        (menu_dir / "AUTORUN.BAT").write_bytes(b"@ECHO OFF\r\nCALL 1_Start.bat\r\n")
        about_txt = (
            f"Title: {title}\r\n"
            f"Year:  {year}\r\n"
            f"Genre: {g.get('genre', '')}\r\n"
            f"Dir:   C:\\W3X\\{short83}\r\n"
            f"CDs:   {', '.join(ordered_discs) if ordered_discs else 'None (HDD)'}\r\n"
        )
        (menu_dir / "2_About.txt").write_bytes(about_txt.encode("cp437", errors="replace"))

        entry_rec = {
            "index": idx,
            "title": title,
            "year": year,
            "genre": g.get("genre", ""),
            "short_orig": short_orig,
            "short83": short83,
            "display_dir": disp_dir,
            "discs": ordered_discs,
            "floppies": ordered_floppies,
            "cd_sub_name": cd_sub_name,
            "cmd_summary": cmd_summary,
            "game_top_dirs": sorted(game_top_dirs),
        }
        manifest_by_s83[short83] = entry_rec
        if streaming:
            batch_manifest.append(entry_rec)
            if len(batch_manifest) >= batch_size:
                _flush_streaming_batch()

    prefetch_ex.shutdown(wait=True)
    shutil.rmtree(zip_cache, ignore_errors=True)

    manifest = [manifest_by_s83[s83] for _, _, s83, _ in prepared if s83 in manifest_by_s83]
    if streaming:
        _flush_streaming_batch(wait_done=True)
        if flush_ex is not None:
            flush_ex.shutdown(wait=True)
        print(f"Finalizing streaming FAT32 VHD FSInfo + Connectix footer -> {vhd_path} ...", flush=True)
        finalize_streaming_fat32_vhd(vhd_path, stream_vhd_mb)
    else:
        # Patch WIN386.EXE against MS-DOS 7.1 FAT32 exit directory-corruption bug if unpatched
        for win386_cand in (win_dir / "SYSTEM" / "WIN386.EXE", win_dir / "system" / "win386.exe"):
            if win386_cand.is_file():
                w386 = win386_cand.read_bytes()
                if b"\x66\xC7\x46\x49\xFF\xFF" in w386:
                    win386_cand.write_bytes(w386.replace(b"\x66\xC7\x46\x49\xFF\xFF", b"\x6A\xFF\x8F\x46\x49\x90"))
                break
        # Pin S3VSND.DRV / VBESVGA.DRV mtimes after game staging as well for WING.DLL hash stability
        wing_epoch = 1797616800
        for drv_name in ("S3VSND.DRV", "VBESVGA.DRV"):
            dp = win_dir / "SYSTEM" / drv_name
            if dp.is_file():
                os.utime(dp, (wing_epoch, wing_epoch))
        if generate_ansi:
            print("Generating MyMenu 80x25 ANSI art (README.ANS) & full metadata cards (README2.ANS)...", flush=True)
            _generate_win3x_ansi_cards(stage_dir / "GAMES", manifest, art_dir=art_dir, xml_path=xml_path, ctx=ansi_ctx, preview_style=preview_style)
        total_bytes = sum(p.stat().st_size for p in stage_dir.rglob("*") if p.is_file())
        need_mb = max(256, int((total_bytes * 1.25) / (1024 * 1024)) + 96)
        size_mb = ((need_mb + 63) // 64) * 64
        print(f"Creating {size_mb} MB FAT32 VHD ({total_bytes/(1024*1024):.1f} MB staged) -> {vhd_path} ...", flush=True)
        create_fat32_vhd(vhd_path, size_mb, stage_dir, label=pack_name[:11].upper())

    (out_dir / "manifest.json").write_text(json.dumps(manifest, indent=2))
    print(f"DONE! Pack built: {vhd_path} ({vhd_path.stat().st_size/(1024*1024):.1f} MB)", flush=True)
    return vhd_path


def _load_win3x_xml_metadata(xml_path: Path | None = None) -> dict[str, dict]:
    """Load full LaunchBox metadata (Notes, Developer, Publisher, Players, Series, etc.) from Windows 3x.xml."""
    import xml.etree.ElementTree as ET
    candidates = []
    if xml_path is not None:
        candidates.append(xml_path)
    candidates.extend([
        EXO_ROOT / "Data" / "Platforms" / "Windows 3x.xml",
        EXO_ROOT / "xml" / "all" / "Windows 3x.xml",
    ])
    src = next((p for p in candidates if p and p.is_file()), None)
    if src is None:
        return {}
    meta_map: dict[str, dict] = {}
    root = ET.parse(src).getroot()
    for g in root.findall("Game"):
        title = (g.findtext("Title") or "").strip()
        if not title:
            continue
        rel = (g.findtext("ReleaseDate") or "").strip()
        year = rel[:4] if len(rel) >= 4 and rel[:4].isdigit() else ""
        genre_raw = (g.findtext("Genre") or "").strip()
        genres = [x.strip() for x in genre_raw.split(";") if x.strip()]
        entry = {
            "title": title,
            "year": year,
            "genres": genres,
            "developer": (g.findtext("Developer") or "").strip(),
            "publisher": (g.findtext("Publisher") or "").strip(),
            "notes": (g.findtext("Notes") or "").strip(),
            "max_players": (g.findtext("MaxPlayers") or "").strip() or "1",
            "play_mode": (g.findtext("PlayMode") or "").strip() or "Single Player",
            "series": (g.findtext("Series") or "").strip(),
            "source": "eXoWin3x",
        }
        meta_map[title.lower()] = entry
        norm = re.sub(r"[^a-z0-9]+", "", title.lower())
        if norm and norm not in meta_map:
            meta_map[norm] = entry
    return meta_map


def _crop_uniform_border(img_bytes: bytes) -> bytes:
    """Auto-crop uniform desktop surrounds (e.g. Win3.1 gray border around centered game windows)."""
    try:
        from PIL import Image
        import io
        im = Image.open(io.BytesIO(img_bytes)).convert("RGB")
        w, h = im.size
        if w < 160 or h < 120:
            return img_bytes
        px = im.load()
        # Sample top-right corner as background surround color (avoids bottom-left ProgMan icon)
        bg = px[w - 2, 2]
        # Only crop if top border is predominantly uniform
        top_same = sum(1 for x in range(0, w, 4) if abs(px[x, 2][0] - bg[0]) + abs(px[x, 2][1] - bg[1]) + abs(px[x, 2][2] - bg[2]) < 18)
        if top_same < (w // 4) * 0.85:
            return img_bytes
        # Find tight bounding box of non-background pixels (ignoring bottom-left 80x90 ProgMan icon)
        x0, y0, x1, y1 = w, h, 0, 0
        for y in range(0, h, 2):
            for x in range(0, w, 2):
                if x < 90 and y > h - 100:
                    continue
                r, g, b = px[x, y]
                if abs(r - bg[0]) + abs(g - bg[1]) + abs(b - bg[2]) >= 18:
                    if x < x0: x0 = x
                    if y < y0: y0 = y
                    if x > x1: x1 = x
                    if y > y1: y1 = y
        cw, ch = x1 - x0, y1 - y0
        if cw >= w * 0.35 and ch >= h * 0.35 and (cw < w * 0.92 or ch < h * 0.92):
            # Also trim thin 22px Win3.1 title bar if present inside crop
            cropped = im.crop((max(0, x0), max(0, y0), min(w, x1 + 2), min(h, y1 + 2)))
            buf = io.BytesIO()
            cropped.save(buf, format="PNG")
            return buf.getvalue()
    except Exception:
        pass
    return img_bytes


def _is_dialog_or_blank_screenshot(img_bytes: bytes) -> bool:
    """Detect blank/white/gray Win3.1 dialog screenshots so ANSI falls back to rich procedural TheDraw art."""
    try:
        from PIL import Image
        import io
        im = Image.open(io.BytesIO(img_bytes)).convert("RGB").resize((80, 48), Image.Resampling.BILINEAR)
        px = list(im.get_flattened_data()) if hasattr(im, "get_flattened_data") else list(im.getdata())
        n = len(px)
        # Count neutral bright/gray dialog pixels (low saturation, high/mid luminance)
        neutral_light = sum(
            1 for r, g, b in px
            if (max(r, g, b) - min(r, g, b)) < 24 and min(r, g, b) >= 150
        )
        # Also count near-black blank screens (>75% pure black)
        near_black = sum(1 for r, g, b in px if max(r, g, b) < 20)
        return (neutral_light / n) > 0.48 or (near_black / n) > 0.78
    except Exception:
        return False


def _init_win3x_ansi_context(art_dir: Path | None = None, xml_path: Path | None = None) -> dict:
    """Pre-load LaunchBox XML metadata & box-art/screenshot index once for fast batch ANSI rendering."""
    conv_str = str(CONVERTER_ROOT)
    if conv_str not in sys.path:
        sys.path.insert(0, conv_str)
    import ansi_studio  # type: ignore
    import mistereadmeans  # type: ignore

    xml_meta = _load_win3x_xml_metadata(xml_path)
    img_root = EXO_ROOT / "Images" / "Windows 3x"
    box_dirs = [
        img_root / "Box - Front",
        img_root / "Screenshot - Game Title",
        img_root / "Screenshot - Gameplay",
        img_root / "Clear Logo",
    ]
    if art_dir is not None and art_dir.is_dir():
        box_dirs.insert(0, art_dir)

    img_map: dict[str, Path] = {}
    for bd in box_dirs:
        if bd.is_dir():
            for p in sorted(bd.iterdir()):
                if p.is_file() and p.suffix.lower() in (".png", ".jpg", ".jpeg"):
                    stem = re.sub(r"-\d+$", "", p.stem).lower()
                    if stem not in img_map:
                        img_map[stem] = p
                    m_short = re.match(r"^\d+_([a-z0-9_]+)$", p.stem.lower())
                    if m_short and m_short.group(1) not in img_map:
                        img_map[m_short.group(1)] = p

    return {
        "ansi_studio": ansi_studio,
        "mistereadmeans": mistereadmeans,
        "xml_meta": xml_meta,
        "img_map": img_map,
        "ai_cache_dir": ansi_studio.default_ai_cache_dir(),
    }


def _generate_win3x_ansi_cards(
    games_dir: Path,
    manifest: list[dict],
    art_dir: Path | None = None,
    xml_path: Path | None = None,
    ctx: dict | None = None,
    preview_style: str = "art",
) -> None:
    """Generate full 80x25 TheDraw ANSI art & LaunchBox metadata card (README.ANS / README2.ANS)."""
    if ctx is None:
        ctx = _init_win3x_ansi_context(art_dir=art_dir, xml_path=xml_path)
    ansi_studio = ctx["ansi_studio"]
    mistereadmeans = ctx["mistereadmeans"]
    xml_meta = ctx["xml_meta"]
    img_map = ctx["img_map"]
    ai_cache_dir = ctx["ai_cache_dir"]

    for item in manifest:
        mdir = games_dir / item["display_dir"]
        if not mdir.is_dir():
            continue
        title = item["title"]
        short83 = (item.get("short83") or "").lower()
        norm_title = re.sub(r"[^a-z0-9]+", "", title.lower())
        xm = xml_meta.get(title.lower()) or xml_meta.get(norm_title) or {}

        year = xm.get("year") or item.get("year") or ""
        genres = xm.get("genres") or [g.strip() for g in str(item.get("genre") or "").split(";") if g.strip()]
        developer = xm.get("developer") or item.get("developer") or ""
        publisher = xm.get("publisher") or item.get("publisher") or ""
        notes = xm.get("notes") or item.get("notes") or f"Windows 3.1 S3 Vision864 accelerated title ({title})."
        max_players = xm.get("max_players") or "1"
        play_mode = xm.get("play_mode") or "Single Player"
        series_raw = xm.get("series") or ""
        discs = item.get("discs") or []
        media_tag = f"CD-ROM ({len(discs)} disc)" if discs else "Hard Disk"
        series_meta = f"{series_raw}; Windows 3.1 S3 Accel; {media_tag}".lstrip("; ")

        # 1. README2.ANS: Full 80x25 structured double-border LaunchBox metadata card
        readme2_bytes, _ = mistereadmeans.render_readme_ans(
            title=title,
            year=year,
            genres=genres,
            developer=developer,
            publisher=publisher,
            notes=notes,
            source="eXoWin3x",
            max_players=max_players,
            play_mode=play_mode,
            series=series_meta,
        )
        (mdir / "README2.ANS").write_bytes(readme2_bytes)

        # 2. README.ANS: Full 80x25 ANSI showcase art + TheDraw .TDF title + bottom metadata bar
        key = re.sub(r"[:/\\*?\"<>|]", "_", title).lower()
        img_p = img_map.get(short83) or img_map.get(title.lower()) or img_map.get(key)
        readme1_bytes = None
        if img_p and img_p.is_file():
            try:
                raw_img = _crop_uniform_border(img_p.read_bytes())
                if not _is_dialog_or_blank_screenshot(raw_img):
                    readme1_bytes = ansi_studio.render_image_master_ansi(
                        image_bytes=raw_img,
                        title=title,
                        year=year,
                        genres=genres,
                        developer=developer,
                        publisher=publisher,
                        notes=notes,
                        max_players=max_players,
                        play_mode=play_mode,
                        series=series_meta,
                        layout="full80",
                        title_style="thedraw",
                        box_art_path=str(img_p),
                    )
            except Exception as exc:
                print(f"  [WARN] image ANSI fallback for {title}: {exc}", flush=True)

        if not readme1_bytes:
            readme1_bytes, _ = ansi_studio.render_master_ansi(
                title=title,
                year=year,
                genres=genres,
                developer=developer,
                publisher=publisher,
                notes=notes,
                source="eXoWin3x",
                max_players=max_players,
                play_mode=play_mode,
                series=series_meta,
                dosname=short83,
                ai_cache_dir=ai_cache_dir,
            )

        # Write README.ANS / README2.ANS according to user preview style preference
        if str(preview_style or "art").strip().lower() == "metadata":
            (mdir / "README.ANS").write_bytes(readme2_bytes)
            (mdir / "README2.ANS").write_bytes(readme1_bytes)
        else:
            (mdir / "README.ANS").write_bytes(readme1_bytes)
            (mdir / "README2.ANS").write_bytes(readme2_bytes)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--games-json", required=True)
    ap.add_argument("--name", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--stage", required=True)
    ap.add_argument("--collection", default="", help="eXoWin3x collection root folder")
    ap.add_argument("--dos-base", default="", help="DOS 7.1 W3XSTART base directory (mbr.bin, vbr0.bin, vbr2.bin, root/)")
    ap.add_argument("--vbesvga-dir", default="", help="Optional VBESVGA driver directory")
    ap.add_argument("--dosassets", default="", help="Optional dosassets directory for FreeDOS CHOICE.EXE")
    ap.add_argument("--ansi", action="store_true", default=True)
    ap.add_argument("--no-ansi", dest="ansi", action="store_false")
    ap.add_argument("--fullscreen-ansi", action="store_true", default=False)
    ap.add_argument("--no-fullscreen-ansi", dest="fullscreen_ansi", action="store_false")
    ap.add_argument("--overlay-delay", type=float, default=2.0)
    ap.add_argument("--preview-style", choices=("art", "metadata"), default="art")
    ap.add_argument("--art-dir", default="")
    ap.add_argument("--xml", default="")
    ap.add_argument("--win-seed", default="")
    ap.add_argument("--sb16-seed", default="")
    ap.add_argument("--stream-vhd-mb", type=int, default=0)
    ap.add_argument("--batch-size", type=int, default=40)
    ap.add_argument("--resume", action="store_true")
    args = ap.parse_args()
    configure_paths(
        collection=args.collection or None,
        dos_base=args.dos_base or None,
        vbesvga_dir=args.vbesvga_dir or None,
        dosassets=args.dosassets or None,
    )
    games = json.loads(Path(args.games_json).read_text())
    build_pack(
        games,
        args.name,
        Path(args.out),
        Path(args.stage),
        generate_ansi=args.ansi,
        resume=args.resume,
        art_dir=Path(args.art_dir) if args.art_dir else None,
        xml_path=Path(args.xml) if args.xml else None,
        win_seed=Path(args.win_seed) if args.win_seed else None,
        sb16_seed=Path(args.sb16_seed) if args.sb16_seed else None,
        stream_vhd_mb=args.stream_vhd_mb,
        batch_size=args.batch_size,
        fullscreen_ansi=args.fullscreen_ansi,
        overlay_delay=args.overlay_delay,
        preview_style=args.preview_style,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

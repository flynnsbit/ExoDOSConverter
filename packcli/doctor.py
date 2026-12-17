"""Environment checks for mister-pack."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

from packcli.config import converter_root, default_collection, default_dosassets, default_output


_DARWIN_VHD_TOOLS = (
    "qemu-img",
    "qemu-system-i386",
    "mformat",
    "mcopy",
    "mmd",
    "mattrib",
    "cabextract",
)


_WIN32_VHD_TOOLS = (
    "qemu-img",
    "qemu-system-i386",
    "mformat",
    "mcopy",
    "mmd",
    "mattrib",
)


def _which(name: str) -> str | None:
    found = shutil.which(name)
    if found:
        return found
    home = Path.home()
    if sys.platform == "win32":
        local_app = Path(os.environ.get("LOCALAPPDATA") or (home / "AppData" / "Local"))
        prefixes = (
            local_app / "eXoDOS Toolkit" / "runtime" / "bin",
            home / ".exodos-toolkit" / "bin",
            Path("C:/Program Files/qemu"),
        )
        for directory in prefixes:
            for ext in (".exe", ".cmd", ".bat", ""):
                candidate = directory / f"{name}{ext}"
                if candidate.is_file():
                    return str(candidate)
        return None
    if sys.platform != "darwin":
        return None
    prefixes = (
        home / ".exodos-toolkit" / "prefix" / "bin",
        home / ".exodos-toolkit" / "bin",
        home / ".mister-dos-pack" / "prefix" / "bin",
        home / ".mister-dos-pack" / "bin",
        Path("/opt/homebrew/bin"),
        Path("/usr/local/bin"),
        Path("/opt/local/bin"),
        home / ".local" / "bin",
    )
    for directory in prefixes:
        candidate = directory / name
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return str(candidate)
    return None


def _msdos71_boot_image(root: Path) -> Path | None:
    """Win95 OSR2 emergency boot disk used to SYS an MS-DOS 7.1 VHD."""

    for sub in ("w95", "msdos71"):
        for name in ("Boot.img", "BOOT.IMG", "boot.img", "BOOT.IMA"):
            candidate = root / sub / name
            if candidate.is_file():
                return candidate
    return None


def _ok(msg: str) -> None:
    print(f"  OK  {msg}")


def _bad(msg: str) -> None:
    print(f"  !!  {msg}")


def run_doctor() -> int:
    print("mister-pack doctor")
    print(f"  converter: {converter_root()}")
    failed = 0

    # Python
    if sys.version_info >= (3, 10):
        _ok(f"Python {sys.version.split()[0]}")
    else:
        _bad(f"Python {sys.version.split()[0]} (need 3.10+)")
        failed += 1

    # dosforge
    exe = shutil.which("dosforge")
    if exe:
        try:
            r = subprocess.run(
                [exe, "--version"], capture_output=True, text=True, timeout=15
            )
            ver = (r.stdout or r.stderr or "").strip().splitlines()[:1]
            _ok(f"dosforge: {exe} {ver[0] if ver else ''}".strip())
        except Exception as exc:
            _bad(f"dosforge found but failed: {exc}")
            failed += 1
    else:
        # module form
        r = subprocess.run(
            [sys.executable, "-m", "dosforge", "--version"],
            capture_output=True,
            text=True,
            timeout=15,
        )
        if r.returncode == 0:
            _ok(f"dosforge module: {(r.stdout or '').strip()}")
        else:
            _bad("dosforge not on PATH (pip install dosforge / sibling checkout)")
            failed += 1

    # converter payloads
    root = converter_root()
    for rel in (
        "data/mister/boot-c.zip",
        "data/mister/distro.zip",
        "data/eXoDOSv6.csv",
    ):
        p = root / rel
        if p.is_file():
            _ok(f"payload {rel}")
        else:
            _bad(f"missing {rel}")
            failed += 1

    for rel, label in (
        ("data/mister/ultrasnd", "ULTRASND tree"),
        ("data/mister/picomem", "PICOMEM tree"),
        ("data/native/picogus", "PicoGUS tools tree"),
        ("data/native/hw", "HW helper BATs"),
    ):
        p = root / rel
        if p.is_dir():
            _ok(f"{label}: {p}")
        else:
            _bad(f"optional missing {label} ({p})")

    # PicoGUS critical DOS tools (always staged for portability)
    for rel, label in (
        ("data/native/picogus/CDMKE.SYS", "CDMKE.SYS (PicoGUS CD)"),
        ("data/native/picogus/PGUSINIT.EXE", "PGUSINIT.EXE"),
        ("data/mister/picomem/PMINIT.EXE", "PMINIT.EXE"),
    ):
        p = root / rel
        if p.is_file():
            _ok(f"payload {label}")
        else:
            _bad(f"missing {label} ({p})")
            failed += 1

    # collection
    coll = default_collection()
    if coll and Path(coll).is_dir():
        exo = Path(coll) / "eXo" / "eXoDOS"
        if exo.is_dir():
            _ok(f"collection: {coll}")
        else:
            _bad(f"collection looks wrong (no eXo/eXoDOS): {coll}")
            failed += 1
    else:
        _bad(
            "EXODOS_COLLECTION not set or missing "
            f"(got {coll!r})"
        )
        failed += 1

    # dosassets (msdos622/Disk1.img, freedos/, and/or w95/Boot.img)
    assets = default_dosassets()
    if assets and Path(assets).is_dir():
        root = Path(assets)
        # If user pointed at a media subfolder, walk up for display
        if root.name.lower() in ("msdos622", "freedos", "w95", "msdos71") and root.parent.is_dir():
            root = root.parent
        msdos = root / "msdos622"
        disk1 = msdos / "Disk1.img"
        if not disk1.is_file():
            disk1 = msdos / "DISK1.IMG"
        freedos = root / "freedos"
        boot_img = _msdos71_boot_image(root)
        _ok(f"dosassets: {root}")
        if disk1.is_file():
            _ok(f"msdos622 install disk: {disk1}")
        elif msdos.is_dir() and boot_img is None and not freedos.is_dir():
            _bad(
                f"msdos622/ present but no Disk1.img under {msdos} "
                "(dosforge msdos622 boot will fail)"
            )
            failed += 1
        if freedos.is_dir():
            _ok(f"freedos assets: {freedos}")
        if boot_img is not None:
            _ok(f"msdos71 install disk: {boot_img}")
        if not disk1.is_file() and not freedos.is_dir() and boot_img is None:
            _bad(
                "no msdos622/Disk1.img, freedos/, or w95/Boot.img under dosassets "
                f"(expected sibling of converter: "
                f"{Path(converter_root()).parent / 'dosforge' / 'dosassets'})"
            )
            failed += 1
    else:
        sibling = Path(converter_root()).parent / "dosforge" / "dosassets"
        _bad(
            f"dosassets missing (got {assets!r}); "
            f"set DOSFORGE_DOSASSETS_DIR or place media at {sibling}"
        )
        failed += 1

    out = default_output()
    _ok(f"default output: {out}")

    # Linux VHD create uses qemu-nbd and wants passwordless sudo.
    # macOS and Windows use mtools and do not.
    if sys.platform == "darwin":
        _ok("macOS VHD create uses mtools (no sudo, no NBD)")
        missing_tools = [name for name in _DARWIN_VHD_TOOLS if _which(name) is None]
        if missing_tools:
            _bad(
                "missing Mac tools: "
                + ", ".join(missing_tools)
                + " — install with: brew install qemu mtools cabextract"
            )
            failed += 1
        else:
            _ok("qemu, mtools, and cabextract are on PATH")
    elif sys.platform == "win32":
        _ok("Windows VHD create uses mtools + expand.exe (no admin, no NBD)")
        missing_tools = [name for name in _WIN32_VHD_TOOLS if _which(name) is None]
        if missing_tools:
            _bad(
                "missing Windows tools: "
                + ", ".join(missing_tools)
                + " — bundle or install qemu & mtools"
            )
            failed += 1
        else:
            _ok("qemu and mtools are available")
    elif shutil.which("sudo"):
        r = subprocess.run(
            ["sudo", "-n", "true"], capture_output=True, timeout=5
        )
        if r.returncode == 0:
            _ok("sudo -n available (NBD/disk ops)")
        else:
            _bad("sudo -n not available (dosforge may prompt / fail headless)")
            # soft fail — not always required on all platforms
    else:
        _bad("sudo not found")

    print()
    if failed:
        print(f"doctor: {failed} problem(s)")
        print(
            "  Install/update open-source engines with:\n"
            "    python3 -m packcli setup\n"
            "  Point at your eXoDOS collection (not auto-downloaded) with:\n"
            "    python3 -m packcli setup --collection /path/to/eXoDOS"
        )
        return 1
    print("doctor: all required checks passed")
    return 0

"""Build a MiSTer pack from a recipe."""

from __future__ import annotations

try:
    import fcntl
except ImportError:
    fcntl = None  # type: ignore[assignment]
import os
import shutil
import sys
import tempfile
import time
from pathlib import Path

from packcli.config import converter_root
from packcli.recipe import PackRecipe, load_recipe


def _supports_byte_range_locks(directory: Path) -> bool:
    """Return True if POSIX fcntl byte-range locks (required by qemu-img) work here."""
    if fcntl is None:
        # Windows uses native Win32 locking; avoid UNC network shares (\\server\share)
        return not str(directory).startswith("\\\\")
    probe = directory / f".lock-probe-{os.getpid()}"
    try:
        with open(probe, "wb") as fh:
            fh.write(b"\x00" * 128)
            fh.flush()
            fcntl.lockf(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB, 1, 101)
            fcntl.lockf(fh.fileno(), fcntl.LOCK_UN, 1, 101)
        return True
    except OSError:
        return False
    finally:
        try:
            probe.unlink()
        except OSError:
            pass


def _choose_work_parent(out_root: str) -> tuple[str, bool]:
    """Choose where to place per-build intermediate staging (.work/).

    Always stage on fast local SSD when ``out_root`` is on an external/network
    volume (``/Volumes/...`` on macOS) or on a filesystem that lacks POSIX
    byte-range locks (e.g. SMB shares where ``qemu-img`` fails with
    ``Failed to lock byte 101: Operation not supported``).
    Returns ``(work_parent_dir, is_external_local_staging)``.
    """
    env_override = (os.environ.get("MISTER_WORK_DIR") or "").strip()
    if env_override:
        os.makedirs(env_override, exist_ok=True)
        return env_override, True

    resolved = os.path.abspath(out_root)
    is_mounted_volume = sys.platform == "darwin" and (
        resolved == "/Volumes" or resolved.startswith("/Volumes/")
    )
    if not is_mounted_volume:
        local_work = os.path.join(resolved, ".work")
        try:
            os.makedirs(local_work, exist_ok=True)
            if _supports_byte_range_locks(Path(local_work)):
                return local_work, False
        except OSError:
            pass

    if sys.platform == "darwin":
        ssd_work = os.path.expanduser("~/Library/Caches/eXoDOS Toolkit/work")
    elif sys.platform == "win32":
        base = os.environ.get("LOCALAPPDATA") or tempfile.gettempdir()
        ssd_work = os.path.join(base, "eXoDOS Toolkit", "work")
    else:
        ssd_work = os.path.join(tempfile.gettempdir(), "exodos-toolkit-work")
    os.makedirs(ssd_work, exist_ok=True)
    return ssd_work, True


def _find_work_ao486_dirs(work_dir: Path) -> list[Path]:
    """Locate ao486 output directories inside per-build work_dir.

    ExoAppState creates a unique build subdir ``work_dir/<buildName>/ao486``
    (or legacy ``work_dir/ao486``). Skip internal staging dirs (``.edc-staging``).
    """
    candidates: list[Path] = []
    direct = work_dir / "ao486"
    if direct.is_dir():
        candidates.append(direct)
    for child in sorted(work_dir.iterdir()):
        if not child.is_dir() or child.name.startswith(".") or child.name == "ao486":
            continue
        nested = child / "ao486"
        if nested.is_dir():
            candidates.append(nested)
    return candidates


def _move_finished_pack(work_dir: Path, final_ao486: Path) -> list[Path]:
    """Move finished pack folder(s) from per-build work_dir into output/ao486."""
    final_ao486.mkdir(parents=True, exist_ok=True)
    moved: list[Path] = []
    for work_ao486 in _find_work_ao486_dirs(work_dir):
        for entry in sorted(work_ao486.iterdir()):
            if not entry.is_dir():
                continue
            dest = final_ao486 / entry.name
            idx = 2
            while dest.exists():
                dest = final_ao486 / f"{entry.name}-{idx}"
                idx += 1
            shutil.move(str(entry), str(dest))
            moved.append(dest)
    return moved


def build_from_recipe(recipe: PackRecipe) -> int:
    recipe = recipe.resolved()
    if recipe.output_format == "direct_zip":
        from packcli.direct_zip import export_direct_zip_from_recipe

        return export_direct_zip_from_recipe(recipe)
    if recipe.collection_type == "exowin3x":
        from packcli.win3x import build_win3x_from_recipe

        return build_win3x_from_recipe(recipe)
    root = str(converter_root())
    sys.path.insert(0, root)

    from exoappstate import ExoAppState
    from logger import Logger
    import dosforgevhd

    if not recipe.collection or not Path(recipe.collection).is_dir():
        print(
            "ERROR: collection path missing. Set EXODOS_COLLECTION or recipe.collection",
            file=sys.stderr,
        )
        return 1
    if not recipe.games:
        print("ERROR: recipe has no games", file=sys.stderr)
        return 1

    out_root = os.path.abspath(recipe.output)
    os.makedirs(out_root, exist_ok=True)

    # Isolate per-build intermediate staging (games/, mymenu/, manuals/, selection.sel).
    # Stage on fast local SSD whenever output is on a NAS/external /Volumes/ mount
    # or lacks POSIX byte-range locks (required by qemu-img).
    work_parent, staged_on_local_ssd = _choose_work_parent(out_root)
    work_dir = tempfile.mkdtemp(prefix="pack-", dir=work_parent)

    try:
        sel_path = os.path.join(work_dir, "selection.sel")
        with open(sel_path, "w", encoding="utf-8") as fh:
            for g in recipe.games:
                fh.write(g + "\n")

        logger = Logger()
        state = ExoAppState(root, logger)
        state.setValue("collectionDir", os.path.abspath(recipe.collection))
        state.setValue("outputDir", work_dir)
        state.setValue("conversionType", "MiSTer")
        state.setValue("downloadOnDemand", "0")
        state.setValue("genreSubFolders", "0")
        state.setValue("longGameFolder", "1" if recipe.long_game_folder else "0")
        state.setValue("debugMode", "0")
        state.setValue("selectionPath", sel_path)
        state.setValue("misterLauncher", recipe.launcher)
        state.setValue("misterUseDosforge", "true")
        state.setValue("misterBootMode", recipe.boot)
        state.setValue("misterDosInstallProfile", "full")
        state.setValue(
            "misterGenerateReadmeAns", "true" if recipe.generate_readme_ans else "false"
        )
        state.setValue("misterReadmePreviewStyle", recipe.readme_preview_style)
        state.setValue("misterFullscreenAnsi", "true" if recipe.fullscreen_ansi else "false")
        state.setValue("misterOverlayDelay", str(recipe.overlay_delay))
        state.setValue("misterIncludeQemm", "true" if recipe.include_qemm else "false")
        state.setValue("misterPreferGus", "true" if recipe.prefer_gus else "false")
        state.setValue("misterTarget", recipe.target)
        state.setValue("preExtractGames", "1")
        if recipe.dosassets:
            state.setValue("misterDosforgeBootAssets", recipe.dosassets)
        if recipe.save_buffer_percent:
            state.setValue("misterSaveBufferPercent", str(recipe.save_buffer_percent))

        print("=== mister-pack build ===", flush=True)
        print("  name:      ", recipe.name, flush=True)
        print("  collection:", recipe.collection, flush=True)
        print("  output:    ", out_root, flush=True)
        if staged_on_local_ssd:
            print("  staging:   ", work_dir, "(local SSD for speed & VHD locking)", flush=True)
        print("  games:     ", len(recipe.games), flush=True)
        print("  target:    ", recipe.target, flush=True)
        print("  audio:     ", recipe.audio, "prefer_gus=", recipe.prefer_gus, flush=True)
        print("  dos/boot:  ", recipe.boot, flush=True)
        print("  preview:   ", recipe.readme_preview_style if recipe.generate_readme_ans else "disabled", flush=True)
        print(
            "  dosforge:  ",
            dosforgevhd.DosforgeVhdBuilder.isAvailable({}),
            flush=True,
        )

        t0 = time.time()
        # MiSTer VHD builds do not use Batocera's 25,000+ file image caches
        if not state.refreshCollection(buildCache=False):
            print("ERROR: collection refresh failed", file=sys.stderr)
            return 1

        state.loadCustomSelection()
        if not state.selectedGames:
            print("ERROR: no games matched selection", file=sys.stderr)
            missing = [g for g in recipe.games if g not in state.fullnameToGameDir]
            print("  missing:", missing, file=sys.stderr)
            from packcli.resolve import resolve_query

            for m in missing[:5]:
                hits = resolve_query(m.split("(")[0].strip(), limit=3)
                if hits:
                    print(f"  try '{m}' →", [h[0] for h in hits], file=sys.stderr)
            return 1

        print("  selected:  ", state.selectedGames, flush=True)
        state.setBuildOutputName(recipe.name)

        original = state._buildConversionConf

        def _conf():
            conf, long_names = original()
            conf["misterBuildName"] = recipe.name
            conf["misterLauncher"] = recipe.launcher
            conf["misterUseDosforge"] = "true"
            conf["misterBootMode"] = recipe.boot
            conf["misterDosInstallProfile"] = "full"
            conf["misterGenerateReadmeAns"] = (
                "true" if recipe.generate_readme_ans else "false"
            )
            conf["misterReadmePreviewStyle"] = recipe.readme_preview_style
            conf["misterFullscreenAnsi"] = "true" if recipe.fullscreen_ansi else "false"
            conf["misterOverlayDelay"] = str(recipe.overlay_delay)
            conf["misterIncludeQemm"] = "true" if recipe.include_qemm else "false"
            conf["misterPreferGus"] = "true" if recipe.prefer_gus else "false"
            conf["misterAudio"] = recipe.audio  # sb | gus → AUTOEXEC audio block
            conf["misterTarget"] = recipe.target  # mister|picomem|picogus|picoide
            conf["preExtractGames"] = True
            conf["misterFastBuild"] = "true"
            conf["misterMoveToStaging"] = "true"
            conf["misterStagingDir"] = os.path.join(work_dir, ".edc-staging")
            assets = state.getValue("misterDosforgeBootAssets")
            if assets:
                conf["misterDosforgeBootAssets"] = assets
            if recipe.save_buffer_percent:
                conf["misterSaveBufferPercent"] = str(recipe.save_buffer_percent)
            return conf, long_names

        state._buildConversionConf = _conf

        try:
            ok = state.runConversion()
        except Exception as exc:
            print("ERROR:", exc, file=sys.stderr)
            import traceback

            traceback.print_exc()
            return 1

        elapsed = (time.time() - t0) / 60.0
        moved_dirs: list[Path] = []
        if ok:
            final_ao486 = Path(out_root) / "ao486"
            if staged_on_local_ssd:
                print(
                    f"Copying finished pack to {final_ao486} (this may take a few minutes over network)…",
                    flush=True,
                )
            moved_dirs = _move_finished_pack(
                Path(work_dir), final_ao486
            )
            if not moved_dirs:
                print(
                    "ERROR: build finished without producing an ao486 VHD output directory",
                    file=sys.stderr,
                )
                ok = False

        print(
            "=== done ok=%s elapsed=%.1f min ===" % (ok, elapsed),
            flush=True,
        )
        if ok:
            for pack_dir in moved_dirs:
                print("  PACK_DIR:", pack_dir, flush=True)
                for p in sorted(pack_dir.rglob("*.vhd")):
                    print("  VHD:", p, flush=True)
        return 0 if ok else 1
    finally:
        shutil.rmtree(work_dir, ignore_errors=True)
        try:
            if os.path.isdir(work_parent) and not os.listdir(work_parent):
                os.rmdir(work_parent)
        except OSError:
            pass


def run_build(recipe_path: str) -> int:
    recipe = load_recipe(recipe_path)
    return build_from_recipe(recipe)

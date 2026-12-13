"""Build a MiSTer pack from a recipe."""

from __future__ import annotations

import os
import shutil
import sys
import tempfile
import time
from pathlib import Path

from packcli.config import converter_root
from packcli.recipe import PackRecipe, load_recipe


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

    # Isolate per-build intermediate staging (games/, mymenu/, manuals/, selection.sel)
    # inside out_root/.work/<tmp> so repeated builds in the same Output folder never
    # collide with ExoConverter's hasMisterPack() check or clutter the output folder.
    work_parent = os.path.join(out_root, ".work")
    os.makedirs(work_parent, exist_ok=True)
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
        if not state.refreshCollection(buildCache=True):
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
            conf["misterIncludeQemm"] = "true" if recipe.include_qemm else "false"
            conf["misterPreferGus"] = "true" if recipe.prefer_gus else "false"
            conf["misterAudio"] = recipe.audio  # sb | gus → AUTOEXEC audio block
            conf["misterTarget"] = recipe.target  # mister|picomem|picogus|picoide
            conf["preExtractGames"] = True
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
            moved_dirs = _move_finished_pack(
                Path(work_dir), Path(out_root) / "ao486"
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

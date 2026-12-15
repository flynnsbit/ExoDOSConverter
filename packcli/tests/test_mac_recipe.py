"""Mac pack-recipe behavior: launcher auto and the 10% save buffer."""

from pathlib import Path

from packcli.headroom import extra_save_bytes
from packcli.recipe import PackRecipe, load_recipe


def test_launcher_auto_is_direct_for_one_game():
    recipe = PackRecipe(name="Doom", games=["DOOM (1993)"], launcher="auto")
    assert recipe.resolved().launcher == "none"


def test_launcher_auto_is_mymenu_for_several_games():
    recipe = PackRecipe(
        name="Pack",
        games=["DOOM (1993)", "Blood (1997)"],
        launcher="auto",
    )
    assert recipe.resolved().launcher == "mymenu"


def test_explicit_launcher_is_kept():
    recipe = PackRecipe(name="Doom", games=["DOOM (1993)"], launcher="mymenu")
    assert recipe.resolved().launcher == "mymenu"


def test_percent_is_loaded_from_yaml(tmp_path: Path):
    path = tmp_path / "pack.yaml"
    path.write_text(
        "\n".join(
            [
                "name: Solo",
                "games:",
                "  - DOOM (1993)",
                "options:",
                "  launcher: auto",
                "  dos: msdos71",
                "  save_buffer_percent: 10",
                "",
            ]
        ),
        encoding="utf-8",
    )
    recipe = load_recipe(path)
    assert recipe.launcher == "none"
    assert recipe.boot == "msdos71"
    assert recipe.save_buffer_percent == 10


def test_unset_percent_does_not_change_mib_top_up():
    builtin = 50 * 1024 * 1024
    # 64 MiB knob adds only the 14 MiB above the built-in 50 MiB.
    assert extra_save_bytes(1_000_000, 64, None, builtin) == 14 * 1024 * 1024


def test_percent_adds_staged_headroom_on_top_of_mib():
    staged = 200 * 1024 * 1024
    builtin = 50 * 1024 * 1024
    extra = extra_save_bytes(staged, 64, 10, builtin)
    assert extra == 14 * 1024 * 1024 + int(staged * 10 / 100)


def test_readme_preview_style_yaml_roundtrip(tmp_path: Path):
    path_art = tmp_path / "art.yaml"
    path_art.write_text(
        "name: ArtPack\ngames:\n  - DOOM (1993)\noptions:\n  readme_preview_style: art\n",
        encoding="utf-8",
    )
    assert load_recipe(path_art).readme_preview_style == "art"

    path_meta = tmp_path / "meta.yaml"
    path_meta.write_text(
        "name: MetaPack\ngames:\n  - DOOM (1993)\noptions:\n  readme_preview_style: metadata\n",
        encoding="utf-8",
    )
    assert load_recipe(path_meta).readme_preview_style == "metadata"


def test_write_readme_ans_swaps_primary_and_secondary(tmp_path: Path):
    from types import SimpleNamespace
    import mistereadmeans

    meta = SimpleNamespace(
        dosname="wcpriv",
        name="Wing Commander: Privateer",
        year="1993",
        genres=["Simulation", "Space"],
        developer="Origin Systems",
        publisher="Electronic Arts",
        desc="Explore the Gemini Sector as a freelance mercenary pilot.",
        source="Commercial",
        maxplayers="1",
        playmode="Single Player",
        series="Wing Commander; Playlist: Roland MT-32",
    )

    art_dir = tmp_path / "art_mode"
    art_dir.mkdir()
    assert mistereadmeans.write_readme_ans(str(art_dir), meta, preview_style="art")
    art_r1 = (art_dir / "README.ANS").read_bytes()
    art_r2 = (art_dir / "README2.ANS").read_bytes()
    assert b"\x1b[" in art_r1 and b"\x1b[" in art_r2
    assert b"MT-32" in art_r1  # 90s art layout includes audio spec block
    assert b"\xc9" in art_r2   # CP437 '╔' double-box metadata card in README2.ANS

    meta_dir = tmp_path / "meta_mode"
    meta_dir.mkdir()
    assert mistereadmeans.write_readme_ans(str(meta_dir), meta, preview_style="metadata")
    meta_r1 = (meta_dir / "README.ANS").read_bytes()
    meta_r2 = (meta_dir / "README2.ANS").read_bytes()
    assert meta_r1 == art_r2
    assert meta_r2 == art_r1


def test_move_finished_pack_finds_nested_build_output_dir(tmp_path: Path):
    from packcli.build import _move_finished_pack

    work = tmp_path / "work"
    nested = work / "DOS_Pack" / "ao486" / "DOS_Pack"
    nested.mkdir(parents=True)
    (nested / "DOS_Pack.vhd").write_bytes(b"vhd")
    # Staging hidden dirs must be ignored
    staging = work / ".edc-staging" / "ao486" / "ignored"
    staging.mkdir(parents=True)

    final_ao486 = tmp_path / "out" / "ao486"
    moved = _move_finished_pack(work, final_ao486)
    assert len(moved) == 1
    assert moved[0] == final_ao486 / "DOS_Pack"
    assert (final_ao486 / "DOS_Pack" / "DOS_Pack.vhd").read_bytes() == b"vhd"


def test_choose_work_parent_uses_local_ssd_for_volumes_mount(tmp_path: Path):
    import os
    import sys
    from packcli.build import _choose_work_parent

    old = os.environ.pop("MISTER_WORK_DIR", None)
    try:
        local_dir, is_local_ssd = _choose_work_parent(str(tmp_path))
        assert is_local_ssd is False
        assert local_dir == str(tmp_path / ".work")

        if sys.platform == "darwin":
            os.environ["MISTER_WORK_DIR"] = str(tmp_path / "ssd-cache")
            vol_dir, is_ssd = _choose_work_parent("/Volumes/_Roms/games/Z486")
            assert is_ssd is True
            assert vol_dir == str(tmp_path / "ssd-cache")
    finally:
        if old is None:
            os.environ.pop("MISTER_WORK_DIR", None)
        else:
            os.environ["MISTER_WORK_DIR"] = old


def test_fullscreen_ansi_recipe_and_mymenu_ini_patch(tmp_path: Path):
    """fullscreen_ansi + overlay_delay round-trip through recipe YAML and MYMENU.INI patching."""
    recipe_file = tmp_path / "fs.yaml"
    recipe_file.write_text(
        "name: ShowcasePack\n"
        "games:\n"
        "  - DOOM (1993)\n"
        "  - Quake (1996)\n"
        "options:\n"
        "  fullscreen_ansi: true\n"
        "  overlay_delay: 1.5\n",
        encoding="utf-8",
    )
    loaded = load_recipe(recipe_file)
    assert loaded.fullscreen_ansi is True
    assert loaded.overlay_delay == 1.5

    import ao486vhd
    from logger import Logger

    mymenu_dir = tmp_path / "mymenu"
    mymenu_dir.mkdir()
    (mymenu_dir / "MYMENU.INI").write_text(
        "[MAIN]\r\nLFN=F\r\nDOLISTDRV=E\r\nFULLSCREENANSI=F\r\n",
        encoding="latin-1",
    )

    builder = ao486vhd.Ao486VhdBuilder(
        str(Path(__file__).resolve().parents[2]),
        str(tmp_path),
        "eXoDOS v6",
        Logger(),
        {"misterFullscreenAnsi": "true", "misterOverlayDelay": "1.5"},
    )
    builder.__patchMyMenuPayload__(str(mymenu_dir))
    patched = (mymenu_dir / "MYMENU.INI").read_text(encoding="latin-1")
    assert "FULLSCREENANSI=T" in patched
    assert "OVERLAYDELAY=1.5" in patched
    assert patched.count("FULLSCREENANSI=") == 1
    assert "LFN=T" in patched
    assert "DOLISTDRV=C" in patched

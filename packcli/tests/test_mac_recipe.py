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
    builtin = 50 * 1024 * 1024
    staged = 200 * 1024 * 1024
    extra = extra_save_bytes(staged, 64, 10, builtin)
    assert extra == 14 * 1024 * 1024 + int(staged * 10 / 100)

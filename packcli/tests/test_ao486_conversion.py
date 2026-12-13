"""Tests for eXoDOS -> MiSTer FPGA AO486 VHD conversion fixes."""

from __future__ import annotations

import os
from pathlib import Path

import dosforgevhd
import mister
import misterbatrules
from packcli.boot_rules import render_boot_files


class _DummyLogger:
    ERROR = "ERROR"
    WARNING = "WARNING"

    def __init__(self) -> None:
        self.messages: list[str] = []

    def log(self, msg: str, level=None) -> None:
        self.messages.append(msg)


class _DummyGameGenerator:
    def __init__(self, game: str, output_dir: Path, game_dir: Path, script_dir: Path) -> None:
        self.game = game
        self.outputDir = str(output_dir)
        self._game_dir = str(game_dir)
        self.scriptDir = str(script_dir)
        self.logger = _DummyLogger()
        self.conversionConf = {"misterTarget": "mister"}
        self.isWin3x = True

    def getLocalGameOutputDir(self) -> str:
        return self._game_dir

    def getLocalGameDataOutputDir(self) -> str:
        return self._game_dir


def test_imgtry_bat_exists_and_uses_imgset_and_chkdrv():
    root = Path(__file__).resolve().parents[2]
    imgtry = root / "data" / "mister" / "IMGTRY.BAT"
    assert imgtry.is_file()
    text = imgtry.read_text(encoding="ascii")
    assert r"C:\DRIVERS\IMGSET.EXE" in text
    assert r"C:\DRIVERS\CHKDRV.EXE" in text


def test_misterbatrules_cd_chd_fallback_and_floppy_direct():
    cd = misterbatrules.apply_r1('imgset ide10 "/cd/7thguest/t7g1.cue"', target="mister")
    assert cd == 'CALL imgtry ide10 D "/cd/7thguest/t7g1.chd" "/cd/7thguest/t7g1.cue"'

    floppy = misterbatrules.apply_r1('imgset fdd0 "/floppy/CKeen6/aliens1.ima"', target="mister")
    assert floppy == 'CALL imgtry fdd0 A "/floppy/CKeen6/aliens1.ima"'

    cond = misterbatrules.apply_r1(
        'if exist CD.SEL imgset ide10 "/cd/Blood/BLOODCD1.cue"', target="mister"
    )
    assert cond == 'if exist CD.SEL CALL imgtry ide10 D "/cd/Blood/BLOODCD1.chd" "/cd/Blood/BLOODCD1.cue"'


def test_msdos71_single_game_boot_calls_runmenu_without_mymenu():
    cfg_b, aut_b = render_boot_files(
        "msdos71", audio="sb", target="mister", include_qemm=True, launcher="single"
    )
    cfg = cfg_b.decode("ascii")
    aut = aut_b.decode("ascii")

    assert r"SHELL=C:\COMMAND.COM /E:1024 /P" in cfg
    assert r"C:\DOS\COMMAND.COM" not in cfg
    assert r"IF EXIST C:\RUNMENU.BAT CALL C:\RUNMENU.BAT" in aut
    assert r"MYMENU.EXE" not in aut
    # QEMM jumps to POSTDRV so SHSUCDX/CTMOUSE are not loaded twice.
    assert "GOTO POSTDRV" in aut
    assert ":POSTDRV" in aut


def test_msdos71_config_respects_include_qemm_false():
    cfg_b, _ = render_boot_files("msdos71", include_qemm=False, launcher="mymenu")
    cfg = cfg_b.decode("ascii")
    assert "[QEMM]" not in cfg
    assert "MENUITEM=QEMM" not in cfg


def test_freedos_uses_jemmex_and_root_command_com():
    cfg_b, aut_b = render_boot_files("freedos", audio="sb", launcher="single")
    cfg = cfg_b.decode("ascii")
    aut = aut_b.decode("ascii")
    assert r"DEVICE=C:\DRIVERS\JEMM386\JEMMEX.EXE" in cfg
    assert r"HIMEMX.EXE" not in cfg
    assert r"SHELL=C:\COMMAND.COM /E:1024 /P" in cfg
    assert r"IF EXIST C:\RUNMENU.BAT CALL C:\RUNMENU.BAT" in aut


def test_resolve_dosassets_msdos71_prefers_w95_with_boot_img(tmp_path: Path):
    assets = tmp_path / "dosassets"
    (assets / "msdos71").mkdir(parents=True)
    (assets / "msdos71" / "readme.txt").write_text("skeleton", encoding="utf-8")
    (assets / "w95").mkdir(parents=True)
    (assets / "w95" / "Boot.img").write_bytes(b"\x00" * 1474560)

    builder = dosforgevhd.DosforgeVhdBuilder(
        str(tmp_path),
        str(tmp_path / "out"),
        "eXoDOS v6",
        _DummyLogger(),
        {"misterDosforgeBootAssets": str(assets)},
    )
    root, mode_path = builder._resolveDosassetsForBootMode("msdos71")
    assert root == str(assets)
    assert mode_path == str(assets / "w95")


def test_resolve_dosassets_msdos71_direct_osr2_folder(tmp_path: Path):
    osr2 = tmp_path / "Microsoft Windows 95B (4.00.1111.osr2) (3.5)"
    osr2.mkdir(parents=True)
    (osr2 / "Boot.img").write_bytes(b"\x00" * 1474560)
    (osr2 / "Disk01.img").write_bytes(b"\x00" * 1474560)

    builder = dosforgevhd.DosforgeVhdBuilder(
        str(tmp_path),
        str(tmp_path / "out"),
        "eXoDOS v6",
        _DummyLogger(),
        {"misterDosforgeBootAssets": str(osr2)},
    )
    root, mode_path = builder._resolveDosassetsForBootMode("msdos71")
    assert root == str(osr2)
    assert mode_path == str(osr2)


def test_resolve_dosassets_msdos71_direct_boot_img_file(tmp_path: Path):
    osr2 = tmp_path / "Win95OSR2"
    osr2.mkdir(parents=True)
    boot_img = osr2 / "Boot.img"
    boot_img.write_bytes(b"\x00" * 1474560)

    builder = dosforgevhd.DosforgeVhdBuilder(
        str(tmp_path),
        str(tmp_path / "out"),
        "eXoDOS v6",
        _DummyLogger(),
        {"misterDosforgeBootAssets": str(boot_img)},
    )
    root, mode_path = builder._resolveDosassetsForBootMode("msdos71")
    assert root == str(osr2)
    assert mode_path == str(osr2)


def test_doom_sound_menu_and_d_drive_conversion(tmp_path: Path):
    out_dir = tmp_path / "out"
    game_dir = out_dir / "DOOM.pc"
    game_dir.mkdir(parents=True)
    (game_dir / "dosbox.bat").write_text("d:\ncall run\n", encoding="ascii")
    (game_dir / "run.bat").write_text(
        "\r\n".join(
            [
                "@echo off",
                'if exist SB16.SEL CONFIG -set "mididevice=default"',
                'if exist SC55.SEL CONFIG -set "mididevice=fluidsynth"',
                'if exist MT32.SEL CONFIG -set "mididevice=mt32"',
                "choice",
                "choice /C:123456 /N Please Choose:",
                'CONFIG -set "mididevice=fluidsynth"',
                "@DOOM",
                "",
            ]
        ),
        encoding="ascii",
    )

    root = Path(__file__).resolve().parents[2]
    g = _DummyGameGenerator("DOOM", out_dir, game_dir, root)
    mister.batsAndMounts(g)

    start_bat = (game_dir / "1_Start.bat").read_text(encoding="latin-1")
    assert "d:\n" in start_bat.lower()
    assert "f:\n" not in start_bat.lower()

    run_bat = (game_dir / "run.bat").read_text(encoding="latin-1")
    lines = [ln.strip() for ln in run_bat.splitlines()]
    assert "jchoice" in lines
    assert "jchoice /C:123456 /N Please Choose:" in lines
    assert "if exist SC55.SEL mt32-pi -g -v" in lines
    assert "if exist MT32.SEL mt32-pi -m -v" in lines
    assert "mt32-pi -g -v" in lines
    assert any(ln.startswith("REM ") and "SB16.SEL" in ln for ln in lines)


def test_blood_conditional_imgmount_and_cue_bin_move(tmp_path: Path):
    out_dir = tmp_path / "out"
    game_dir = out_dir / "Blood.pc"
    cd_dir = game_dir / "cd"
    cd_dir.mkdir(parents=True)
    (cd_dir / "BLOODCD1.cue").write_text(
        'FILE "TRACK_DATA.BIN" BINARY\n  TRACK 01 MODE1/2352\n', encoding="ascii"
    )
    (cd_dir / "TRACK_DATA.BIN").write_bytes(b"binary-disc")
    (game_dir / "dosbox.bat").write_text("call run\n", encoding="ascii")
    (game_dir / "run.bat").write_text(
        "\r\n".join(
            [
                "@echo off",
                "if exist CD.SEL imgmount d C:\\cd\\BLOODCD1.cue -t cdrom",
                "imgmount -u d",
                "choice",
                "",
            ]
        ),
        encoding="ascii",
    )

    root = Path(__file__).resolve().parents[2]
    g = _DummyGameGenerator("Blood", out_dir, game_dir, root)
    mister.batsAndMounts(g)

    run_bat = (game_dir / "run.bat").read_text(encoding="latin-1")
    assert 'if exist CD.SEL CALL imgtry ide10 D "/cd/Blood/BLOODCD1.chd" "/cd/Blood/BLOODCD1.cue"' in run_bat
    assert "REM imgmount -u d" in run_bat
    assert (out_dir / "cd" / "Blood" / "BLOODCD1.cue").is_file()
    assert (out_dir / "cd" / "Blood" / "TRACK_DATA.BIN").is_file()

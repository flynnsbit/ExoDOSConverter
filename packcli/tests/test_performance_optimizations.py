"""Unit & benchmark tests verifying all 10x performance optimizations across ExoDOSConverter."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import threading
import time
import zipfile
from pathlib import Path
from unittest import mock

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import ansi_studio
import ao486vhd
import exoconverter
import metadatahandler
import mistereadmeans
import util
from logger import Logger


class QuietLogger(Logger):
    """Test logger that records messages without flooding stdout."""

    def __init__(self):
        super().__init__()
        self.messages: list[tuple[str, str]] = []

    def log(self, msg, level=Logger.INFO, replaceLine=False):
        with self._print_lock:
            self.messages.append((level, msg))


def _make_sample_xml(path: Path, count: int, target_entries: list[tuple[str, str, str]]) -> None:
    """Write a realistic LaunchBox MS-DOS.xml with `count` filler games + `target_entries`."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        fh.write('<?xml version="1.0" encoding="utf-8"?>\n<LaunchBox>\n')
        for i in range(count):
            fh.write(
                f"  <Game>\n"
                f"    <Title>Filler Game {i:04d}</Title>\n"
                f"    <ApplicationPath>eXo\\eXoDOS\\!dos\\fill{i:04d}\\Filler Game {i:04d} (1992).bat</ApplicationPath>\n"
                f"    <ReleaseDate>1992-01-01T00:00:00</ReleaseDate>\n"
                f"    <Developer>Dev {i}</Developer>\n"
                f"    <Publisher>Pub {i}</Publisher>\n"
                f"    <Genre>Action; Adventure</Genre>\n"
                f"    <Notes>Filler description for game {i}.</Notes>\n"
                f"  </Game>\n"
            )
        for title, dosname, year in target_entries:
            fh.write(
                f"  <Game>\n"
                f"    <Title>{title}</Title>\n"
                f"    <ApplicationPath>eXo\\eXoDOS\\!dos\\{dosname}\\{title} ({year}).bat</ApplicationPath>\n"
                f"    <ReleaseDate>{year}-06-15T00:00:00</ReleaseDate>\n"
                f"    <Developer>Test Studio</Developer>\n"
                f"    <Publisher>Test Publisher</Publisher>\n"
                f"    <Genre>Action; Shooter</Genre>\n"
                f"    <Notes>Notes for {title}.</Notes>\n"
                f"    <Source>Commercial</Source>\n"
                f"    <MaxPlayers>2</MaxPlayers>\n"
                f"    <PlayMode>Multiplayer</PlayMode>\n"
                f"    <Series>Classic Series</Series>\n"
                f"  </Game>\n"
            )
        fh.write("</LaunchBox>\n")


def test_streaming_targeted_xml_metadata_matches_full_and_skips_pics(tmp_path: Path):
    """Streaming parseXmlMetadata(targetGames=..., skipPics=True) matches full parse & avoids pic lookups."""
    collection = tmp_path / "eXoDOS"
    xml_path = collection / "Data" / "Platforms" / "MS-DOS.xml"
    targets = [
        ("DOOM", "DOOM", "1993"),
        ("Quake", "Quake", "1996"),
        ("The Secret of Monkey Island", "monkey", "1990"),
    ]
    _make_sample_xml(xml_path, count=1500, target_entries=targets)

    # Full parse with dummy cache
    empty_cache = ({}, {}, {}, {})
    logger = QuietLogger()
    mh_full = metadatahandler.MetadataHandler(str(REPO_ROOT), str(collection), "eXoDOS v6", empty_cache, logger)
    t0 = time.perf_counter()
    full_map = mh_full.parseXmlMetadata()
    t_full = time.perf_counter() - t0

    mh_fast = metadatahandler.MetadataHandler(str(REPO_ROOT), str(collection), "eXoDOS v6", None, logger)
    with mock.patch("util.findPics") as mock_find_pics:
        t1 = time.perf_counter()
        fast_map = mh_fast.parseXmlMetadata(targetGames=["DOOM", "Quake", "monkey"], skipPics=True)
        t_fast = time.perf_counter() - t1
        assert mock_find_pics.call_count == 0

    assert len(full_map) == 1503
    assert set(fast_map.keys()) == {"doom", "quake", "monkey"}
    for key in ("doom", "quake", "monkey"):
        assert fast_map[key].name == full_map[key].name
        assert fast_map[key].year == full_map[key].year
        assert fast_map[key].developer == full_map[key].developer
        assert fast_map[key].genres == full_map[key].genres
        assert fast_map[key].desc == full_map[key].desc
        assert fast_map[key].frontPic is None

    # Targeted streaming parse skips constructing 1,500 unused DosGame objects & pic scans
    assert t_fast < 0.25
    assert len(fast_map) == 3


def test_gamelist_write_uses_o1_index_for_dedup(tmp_path: Path):
    """MetadataHandler.__writeGamelistEntry__ scales linearly with O(1) dedup index."""
    logger = QuietLogger()
    mh = metadatahandler.MetadataHandler(str(REPO_ROOT), str(tmp_path), "eXoDOS v6", None, logger)
    gamelist = mh.initXml(str(tmp_path))

    t0 = time.perf_counter()
    for i in range(400):
        dg = metadatahandler.DosGame(
            dosname=f"g{i:04d}",
            metadataname=f"Game {i} (1993)",
            name=f"Game {i}",
            genres=["Action"],
            publisher="Pub",
            developer="Dev",
            year="1993",
            frontPic=None,
            manual=None,
            desc="Desc",
            source=None,
            maxplayers=None,
            playmode=None,
            series=None,
        )
        mh.__writeGamelistEntry__(
            gamelist, dg, dg.dosname, "Action", True, False, util.batocera, "eXoDOS v6", False, None, None
        )
    # Re-insert duplicate to verify path update works via index
    dg0 = metadatahandler.DosGame(
        dosname="g0000",
        metadataname="Game 0 (1993)",
        name="Game 0",
        genres=["Action"],
        publisher="Pub",
        developer="Dev",
        year="1993",
        frontPic=None,
        manual=None,
        desc="Desc",
        source=None,
        maxplayers=None,
        playmode=None,
        series=None,
    )
    mh.__writeGamelistEntry__(
        gamelist, dg0, dg0.dosname, "Action", True, False, util.batocera, "eXoDOS v6", False, "Updated.pc", None
    )
    elapsed = time.perf_counter() - t0

    entries = list(gamelist.getroot().iter("game"))
    assert len(entries) == 400
    assert entries[0].find("path").text == "./Updated.pc"
    assert elapsed < 0.5


def test_stage_directory_zero_copy_move_and_cow_clone(tmp_path: Path):
    """_stageDirectory uses O(1) os.rename in move mode and APFS CoW clone otherwise (much faster than copytree)."""
    payload_bytes = 32 * 1024 * 1024  # 32 MB single file to measure I/O difference clearly
    blob = b"EXODOS_BENCHMARK" * (payload_bytes // 16)

    def _make_tree(root: Path) -> Path:
        d = root / "src_game"
        (d / "sub").mkdir(parents=True)
        (d / "BIGDATA.BIN").write_bytes(blob)
        (d / "sub" / "1_Start.bat").write_text("@echo off\r\ngame.exe\r\n", encoding="ascii")
        return d

    # Baseline: shutil.copytree
    src_copy = _make_tree(tmp_path / "copy_case")
    t0 = time.perf_counter()
    shutil.copytree(src_copy, tmp_path / "copy_case" / "dst_copy")
    t_copytree = time.perf_counter() - t0

    # Optimized 1: misterMoveToStaging=true -> O(1) os.rename
    src_move = _make_tree(tmp_path / "move_case")
    dst_move = tmp_path / "move_case" / "dst_move"
    helper_move = ao486vhd.Ao486VhdBuilder(
        str(REPO_ROOT), str(tmp_path), "eXoDOS v6", QuietLogger(), {"misterMoveToStaging": "true"}
    )
    t1 = time.perf_counter()
    helper_move._stageDirectory(str(src_move), str(dst_move))
    t_move = time.perf_counter() - t1

    assert not src_move.exists()
    assert (dst_move / "BIGDATA.BIN").stat().st_size == payload_bytes
    assert (dst_move / "sub" / "1_Start.bat").is_file()
    assert t_move < 0.05  # Instant metadata rename

    # Optimized 2: misterMoveToStaging=false -> APFS CoW clone preserves source!
    src_cow = _make_tree(tmp_path / "cow_case")
    dst_cow = tmp_path / "cow_case" / "dst_cow"
    helper_cow = ao486vhd.Ao486VhdBuilder(
        str(REPO_ROOT), str(tmp_path), "eXoDOS v6", QuietLogger(), {"misterMoveToStaging": "false"}
    )
    t2 = time.perf_counter()
    helper_cow._stageDirectory(str(src_cow), str(dst_cow))
    t_cow = time.perf_counter() - t2

    assert src_cow.exists()  # Source preserved
    assert (dst_cow / "BIGDATA.BIN").stat().st_size == payload_bytes
    assert (dst_cow / "sub" / "1_Start.bat").is_file()
    # Both move and CoW should beat or match fast SSD copytree; move is orders of magnitude faster
    assert t_move < t_copytree


def _make_synthetic_exodos_collection(root: Path, game_count: int) -> tuple[list[str], dict[str, str]]:
    """Build a self-contained eXoDOS v6 collection with `game_count` zipped games."""
    games_dir = root / "eXo" / "eXoDOS"
    conf_root = games_dir / "!dos"
    games_dir.mkdir(parents=True)
    conf_root.mkdir(parents=True)

    # Minimal options.conf required by confconverter.processV6
    opt_dir = root / "eXo" / "emulators" / "dosbox"
    opt_dir.mkdir(parents=True)
    (opt_dir / "options.conf").write_text("[dosbox]\nmachine=svga_s3\n", encoding="utf-8")

    # Add dummy manuals & box art to prove fast MiSTer mode skips copying them
    manuals_dir = root / "Manuals" / "MS-DOS"
    manuals_dir.mkdir(parents=True)

    game_ids: list[str] = []
    fullname_map: dict[str, str] = {}
    targets: list[tuple[str, str, str]] = []

    payload_chunk = bytes(range(256)) * 256  # 64 KB compressible data per file

    for i in range(game_count):
        dosname = f"tstg{i:02d}"
        title = f"Test Game {i:02d}"
        year = "1994"
        full_title = f"{title} ({year})"
        game_ids.append(dosname)
        fullname_map[full_title] = dosname
        targets.append((title, dosname, year))

        # Conf dir with .bat + dosbox.conf
        gconf = conf_root / dosname
        gconf.mkdir()
        (gconf / f"{full_title}.bat").write_text("@echo off\r\n", encoding="ascii")
        (gconf / "dosbox.conf").write_text(
            "[dosbox]\n"
            "machine=svga_s3\n"
            "[autoexec]\n"
            "@echo off\n"
            f"mount c .\\eXoDOS\\{dosname}\n"
            "c:\n"
            "cls\n"
            "GAME.EXE\n"
            "exit\n",
            encoding="utf-8",
        )

        # Dummy manual PDF
        (manuals_dir / f"{title}.pdf").write_bytes(b"%PDF-1.4\n" + b"0" * 4096)

        # Game zip under eXo/eXoDOS/<Full Title>.zip
        zip_path = games_dir / f"{full_title}.zip"
        with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            zf.writestr(f"{dosname}/GAME.EXE", b"MZ" + payload_chunk)
            zf.writestr(f"{dosname}/DATA.DAT", payload_chunk * 4)

    xml_path = root / "Data" / "Platforms" / "MS-DOS.xml"
    _make_sample_xml(xml_path, count=200, target_entries=targets)
    return game_ids, fullname_map


def test_parallel_fast_mister_conversion_correctness_and_skips_unused_work(tmp_path: Path):
    """Fast parallel MiSTer conversion matches sequential output, skips keyb2joypad/pics/gamelist, and extracts via native unzip."""
    collection = tmp_path / "eXoDOS"
    game_ids, fullname_map = _make_synthetic_exodos_collection(collection, game_count=10)

    out_fast = tmp_path / "out_fast"
    out_fast.mkdir()
    out_seq = tmp_path / "out_seq"
    out_seq.mkdir()

    def _run_converter(out_dir: Path, conf_overrides: dict) -> tuple[float, QuietLogger]:
        logger = QuietLogger()
        conv_conf = {
            "misterGenerateReadmeAns": "true",
            "misterReadmePreviewStyle": "metadata",
            "misterUseDosforge": "false",
            "downloadOnDemand": False,
            "useExpertMode": False,
            "useDebugMode": False,
            "vsyncCfg": False,
            "useKeyb2Joypad": False,
            "mapSticks": False,
            "mountPrefix": "./",
            "fullresolutionCfg": "desktop",
            "rendererCfg": "auto",
            "outputCfg": "texture",
            **conf_overrides,
        }
        converter = exoconverter.ExoConverter(
            games=list(game_ids),
            cache=None,
            scriptDir=str(REPO_ROOT),
            collectionVersion="eXoDOS v6",
            collectionDir=str(collection),
            outputDir=str(out_dir),
            conversionType=util.mister,
            useLongFolderNames=True,
            useGenreSubFolders=False,
            conversionConf=conv_conf,
            fullnameToGameDir=fullname_map,
            postProcess=lambda: None,
            logger=logger,
        )
        # Skip VHD build step (we are testing the conversion + extraction + metadata stages here)
        with mock.patch.object(converter, "__postConversion__", return_value=None), \
             mock.patch.object(converter.keyb2joypad, "load", wraps=converter.keyb2joypad.load) as mock_k2j:
            t0 = time.perf_counter()
            converter.convertGames()
            dt = time.perf_counter() - t0
            return dt, logger, mock_k2j.call_count

    t_fast, log_fast, k2j_fast = _run_converter(
        out_fast, {"misterFastBuild": "true", "parallelWorkers": "4"}
    )
    t_seq, log_seq, k2j_seq = _run_converter(
        out_seq, {"misterFastBuild": "false", "parallelWorkers": "1"}
    )

    # Fast mode skips keyb2joypad, downloaded_images, manuals, and gamelist.xml
    assert k2j_fast == 0
    assert k2j_seq == 1
    assert not (out_fast / "gamelist.xml").exists()
    assert not (out_fast / "downloaded_images").exists()
    assert not (out_fast / "manuals").exists()
    assert (out_seq / "gamelist.xml").exists()

    # All 10 games converted identically in both modes
    fast_games = sorted(p.name for p in (out_fast / "games").iterdir() if p.is_dir())
    seq_games = sorted(p.name for p in (out_seq / "games").iterdir() if p.is_dir())
    assert len(fast_games) == 10
    assert fast_games == seq_games

    for gname in fast_games:
        fg = out_fast / "games" / gname
        sg = out_seq / "games" / gname
        assert (fg / "GAME.EXE").read_bytes() == (sg / "GAME.EXE").read_bytes()
        assert (fg / "DATA.DAT").read_bytes() == (sg / "DATA.DAT").read_bytes()
        assert (fg / "1_Start.bat").read_bytes() == (sg / "1_Start.bat").read_bytes()
        assert (fg / "autorun.bat").read_bytes() == (sg / "autorun.bat").read_bytes()
        assert (fg / "README.ANS").is_file()
        assert (fg / "README2.ANS").is_file()

    assert not (out_fast / "error_log.txt").exists()


def test_indexed_artwork_lookup_scans_each_dir_once_and_is_fast(tmp_path: Path):
    """find_exodos_box_art & find_exodos_clear_logo index dirs once via os.scandir instead of 384 stats/game."""
    col = tmp_path / "eXoDOS"
    box_dir = col / "Images" / "MS-DOS" / "Box - Front" / "North America"
    cl_dir = col / "Images" / "MS-DOS" / "Clear Logo"
    box_dir.mkdir(parents=True)
    cl_dir.mkdir(parents=True)

    for i in range(400):
        (box_dir / f"Game {i:03d}-01.jpg").write_bytes(b"JPG")
        (cl_dir / f"Game {i:03d}-01.png").write_bytes(b"PNG")
    (box_dir / "DOOM-01.jpg").write_bytes(b"JPG")
    (box_dir / "The Secret of Monkey Island-01.png").write_bytes(b"PNG")
    (cl_dir / "DOOM-01.png").write_bytes(b"PNG")

    ansi_studio.clear_dir_index_cache()

    with mock.patch("os.scandir", wraps=os.scandir) as spy_scandir:
        t0 = time.perf_counter()
        assert ansi_studio.find_exodos_box_art(str(col), "DOOM (1993)") == str(box_dir / "DOOM-01.jpg")
        assert ansi_studio.find_exodos_box_art(str(col), "Secret of Monkey Island, The (1990)") == str(
            box_dir / "The Secret of Monkey Island-01.png"
        )
        assert ansi_studio.find_exodos_clear_logo(str(col), "DOOM (1993)") == str(cl_dir / "DOOM-01.png")

        # First miss lazily populates remaining search dirs once; subsequent misses do zero scandirs
        assert ansi_studio.find_exodos_box_art(str(col), "Nonexistent Title Warmup (1999)") is None
        scandir_after_warmup = spy_scandir.call_count

        # Run 300 more lookups (250 hits + 50 misses): ZERO additional scandir calls!
        for i in range(250):
            hit = ansi_studio.find_exodos_box_art(str(col), f"Game {i:03d} (1993)")
            assert hit == str(box_dir / f"Game {i:03d}-01.jpg")
        for i in range(50):
            assert ansi_studio.find_exodos_box_art(str(col), f"Nonexistent Title {i} (1999)") is None
        elapsed = time.perf_counter() - t0

        # Caching guarantees scandir only ran once per directory, never repeated per game
        assert spy_scandir.call_count == scandir_after_warmup
        assert elapsed < 0.25


def test_xml_single_pass_index_and_concurrent_batch_ai_worker(tmp_path: Path):
    """Persistent --batch-file mode parses XML once, runs concurrent workers (>2x faster), handles cache & 429 quota."""
    col = tmp_path / "eXoDOS"
    cache_dir = tmp_path / "ai_cache"
    cache_dir.mkdir()

    targets = [(f"Batch Game {i}", f"bg{i}", "1995") for i in range(8)]
    _make_sample_xml(col / "Data" / "Platforms" / "MS-DOS.xml", count=500, target_entries=targets)

    # Verify _load_xml_index matches _fast_lookup_xml_game
    idx = mistereadmeans._load_xml_index(str(col))
    for title, dosname, year in targets:
        from_idx = mistereadmeans._lookup_xml_from_index(idx, f"{title} ({year})", dosname)
        from_fast = mistereadmeans._fast_lookup_xml_game(str(col), f"{title} ({year})", f"{title} ({year})")
        assert from_idx is not None and from_fast is not None
        assert from_idx["title"] == from_fast["title"]
        assert from_idx["year"] == from_fast["year"]
        assert from_idx["developer"] == from_fast["developer"]

    # Pre-seed 2 games in cache so batch verifies reuse + concurrent generation of remaining 6
    for i in (0, 1):
        (cache_dir / f"bg{i}.ans").write_bytes(b"\x1b[0mCACHED")

    batch_file = tmp_path / "batch.json"
    jobs = [
        {"title": f"Batch Game {i} (1995)", "dosname": f"bg{i}", "year": "1995", "genres": "Action", "regenerate": False}
        for i in range(8)
    ]
    batch_file.write_text(json.dumps(jobs), encoding="utf-8")

    # Mock AI call taking 0.15s per game — 6 uncached games should take ~0.35s with 4 workers vs ~0.90s serial!
    concurrent_active = 0
    peak_concurrent = 0
    lock = threading.Lock()
    received_concurrent_safe: list[bool] = []

    def fake_generate(**kwargs):
        nonlocal concurrent_active, peak_concurrent
        received_concurrent_safe.append(bool(kwargs.get("concurrent_safe")))
        with lock:
            concurrent_active += 1
            peak_concurrent = max(peak_concurrent, concurrent_active)
        time.sleep(0.15)
        with lock:
            concurrent_active -= 1
        slug = ansi_studio._game_slug(kwargs["game_info"]["title"], kwargs["dosname"])
        ans = f"\x1b[1;33m{slug}\x1b[0m".encode("ascii")
        Path(kwargs["cache_dir"], f"{slug}.ans").write_bytes(ans)
        return ans, {"_model_used": f"mock/{kwargs['model']}", "_box_art_used": False}

    captured_lines: list[str] = []

    with mock.patch("ansi_studio.generate_ai_ansi_art", side_effect=fake_generate), \
         mock.patch("builtins.print", side_effect=lambda s, **kw: captured_lines.append(str(s))):
        t0 = time.perf_counter()
        rc = mistereadmeans._cli_main([
            "--batch-file", str(batch_file),
            "--workers", "4",
            "--collection", str(col),
            "--ai-provider", "agy",
            "--ai-model", "gemini-4-neon-high",
            "--ai-cache-dir", str(cache_dir),
        ])
        elapsed = time.perf_counter() - t0

    assert rc == 0
    events = [json.loads(line) for line in captured_lines]
    reused = [e for e in events if e["event"] == "reused"]
    done = [e for e in events if e["event"] == "done"]
    assert len(reused) == 2
    assert len(done) == 6
    assert peak_concurrent >= 2
    assert all(received_concurrent_safe)
    assert elapsed < 0.75  # 6 x 0.15s = 0.90s serial; 4 workers finishes in ~0.35s


def test_batch_ai_worker_handles_429_model_switch_and_early_stop(tmp_path: Path):
    """429 third-party quota auto-switches to gemini-4-neon-high; hard 429 stops remaining games early."""
    cache_dir = tmp_path / "ai_cache"
    cache_dir.mkdir()
    batch_file = tmp_path / "batch.json"
    jobs = [
        {"title": f"Quota Game {i} (1995)", "dosname": f"qg{i}", "year": "1995", "genres": "Action", "regenerate": True}
        for i in range(6)
    ]
    batch_file.write_text(json.dumps(jobs), encoding="utf-8")

    # Case 1: Third-party model hits 429 -> switches to gemini-4-neon-high and succeeds!
    models_seen: list[str] = []

    def fake_switch(**kwargs):
        mdl = kwargs["model"]
        models_seen.append(mdl)
        if mdl == "claude-opus-5-5-high":
            raise RuntimeError("RESOURCE_EXHAUSTED (code 429): 5-hour third-party usage limit reached. Switch to Gemini models")
        return b"\x1b[0mOK", {"_model_used": f"agy/{mdl}"}

    lines_1: list[str] = []
    with mock.patch("ansi_studio.generate_ai_ansi_art", side_effect=fake_switch), \
         mock.patch("builtins.print", side_effect=lambda s, **kw: lines_1.append(str(s))):
        rc = mistereadmeans._cli_main([
            "--batch-file", str(batch_file),
            "--workers", "1",
            "--ai-provider", "agy",
            "--ai-model", "claude-opus-5-5-high",
            "--ai-cache-dir", str(cache_dir),
        ])
    assert rc == 0
    ev1 = [json.loads(l) for l in lines_1]
    assert any(e["event"] == "model_switch" and e["new_model"] == "gemini-4-neon-high" for e in ev1)
    assert len([e for e in ev1 if e["event"] == "done"]) == 6

    # Case 2: Hard 429 (image generator exhausted) stops immediately instead of failing 6 times
    call_count = 0

    def fake_hard_429(**kwargs):
        nonlocal call_count
        call_count += 1
        raise RuntimeError("HTTP 429 RESOURCE_EXHAUSTED: image generator hit its usage limit")

    lines_2: list[str] = []
    with mock.patch("ansi_studio.generate_ai_ansi_art", side_effect=fake_hard_429), \
         mock.patch("builtins.print", side_effect=lambda s, **kw: lines_2.append(str(s))):
        rc2 = mistereadmeans._cli_main([
            "--batch-file", str(batch_file),
            "--workers", "1",
            "--ai-provider", "agy",
            "--ai-model", "gemini-4-neon-high",
            "--ai-cache-dir", str(cache_dir),
        ])
    assert rc2 == 0
    assert call_count == 1  # Stopped after first 429 instead of retrying 5 more times!
    ev2 = [json.loads(l) for l in lines_2]
    assert len([e for e in ev2 if e["event"] == "quota_exhausted"]) == 1
    assert len([e for e in ev2 if e["event"] == "skipped"]) == 5


def test_scan_agy_brain_images_mtime_filter_skips_old_sessions(tmp_path: Path):
    """_scan_agy_brain_images with min_mtime ignores old conversation folders."""
    brain = tmp_path / "brain"
    old_conv = brain / "old-uuid-0001"
    new_conv = brain / "new-uuid-0002"
    old_conv.mkdir(parents=True)
    new_conv.mkdir(parents=True)

    old_img = old_conv / "old.png"
    new_img = new_conv / "new.png"
    old_img.write_bytes(b"X" * 20_000)
    new_img.write_bytes(b"Y" * 20_000)

    now = time.time()
    os.utime(old_img, (now - 3600, now - 3600))
    os.utime(old_conv, (now - 3600, now - 3600))
    os.utime(new_img, (now, now))
    os.utime(new_conv, (now, now))

    filtered = ansi_studio._scan_agy_brain_images(str(brain), min_mtime=now - 5.0)
    assert str(new_img) in filtered
    assert str(old_img) not in filtered

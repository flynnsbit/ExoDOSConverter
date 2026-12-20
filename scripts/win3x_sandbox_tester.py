#!/usr/bin/env python3
"""Automated parallel QEMU Windows 3.1 sandbox tester for MiSTer eXoWin3x packs.

Uses our custom MiSTer ao486-sandbox qemu-system-i386 (native ATA 0xFA IMGSET.EXE
CD-ROM mounting) with an ephemeral APFS CoW backing clone that sets C:\\W3X\\USE_VBE.FLG
so 1_Start.bat loads VBESVGA.DRV 640x480x256 in QEMU while leaving the real MiSTer VHD
100% untouched (S3VSND.DRV + VDDS3VSN.386 + fastmmio=on).
"""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
import json
import os
from pathlib import Path
import re
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import time
from typing import Any
import zlib

SANDBOX_ROOT = Path("/Users/flynnsbit/Projects/ao486-sandbox")
QEMU_BIN = SANDBOX_ROOT / "build" / "qemu-system-i386"
MTOOLS_BIN = Path("/opt/homebrew/bin")
QEMU_IMG = str(MTOOLS_BIN / "qemu-img")
MDIR = str(MTOOLS_BIN / "mdir")
MDEL = str(MTOOLS_BIN / "mdel")
MREN = str(MTOOLS_BIN / "mren")
MCOPY = str(MTOOLS_BIN / "mcopy")

sys.path.insert(0, str(SANDBOX_ROOT))
from ao486_sandbox import fix_fat32_fsinfo, _CHAR_TO_QKEY  # type: ignore


def qmp_connect(sock_path: Path, timeout: float = 10.0) -> socket.socket:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if sock_path.exists():
            try:
                s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                s.settimeout(5.0)
                s.connect(str(sock_path))
                buf = b""
                while b"\n" not in buf:
                    buf += s.recv(4096)
                s.sendall(b'{"execute":"qmp_capabilities"}\n')
                buf = b""
                while b"\n" not in buf:
                    buf += s.recv(4096)
                return s
            except OSError:
                time.sleep(0.1)
        else:
            time.sleep(0.1)
    raise RuntimeError(f"QMP connect timed out: {sock_path}")


def qmp_cmd(sock: socket.socket, execute: str, arguments: dict | None = None) -> dict:
    payload: dict[str, Any] = {"execute": execute}
    if arguments:
        payload["arguments"] = arguments
    sock.sendall((json.dumps(payload) + "\n").encode())
    buf = b""
    while True:
        chunk = sock.recv(65536)
        if not chunk:
            break
        buf += chunk
        while b"\n" in buf:
            line, buf = buf.split(b"\n", 1)
            msg = json.loads(line.decode(errors="replace"))
            if "return" in msg or "error" in msg:
                return msg
    return {}


def qmp_send_key(sock: socket.socket, qkey: str, shift: bool = False, alt: bool = False) -> None:
    keys = []
    if alt:
        keys.append({"type": "qcode", "data": "alt"})
    if shift:
        keys.append({"type": "qcode", "data": "shift"})
    keys.append({"type": "qcode", "data": qkey})
    qmp_cmd(sock, "send-key", {"keys": keys, "hold-time": 50})


def qmp_type(sock: socket.socket, text: str, delay: float = 0.06) -> None:
    for ch in text:
        if ch in _CHAR_TO_QKEY:
            qk, sh = _CHAR_TO_QKEY[ch]
        elif "a" <= ch <= "z":
            qk, sh = ch, False
        elif "A" <= ch <= "Z":
            qk, sh = ch.lower(), True
        elif "0" <= ch <= "9":
            qk, sh = ch, False
        else:
            continue
        qmp_send_key(sock, qk, sh)
        time.sleep(delay)


def _parse_ppm(ppm_path: Path) -> tuple[int, int, bytes]:
    raw = ppm_path.read_bytes()
    # P6\nW H\n255\n<rgb>
    idx = 0
    tokens: list[bytes] = []
    n = len(raw)
    while len(tokens) < 4 and idx < n:
        while idx < n and raw[idx] in b" \t\r\n":
            idx += 1
        if idx < n and raw[idx] == ord("#"):
            while idx < n and raw[idx] != ord("\n"):
                idx += 1
            continue
        start = idx
        while idx < n and raw[idx] not in b" \t\r\n":
            idx += 1
        tokens.append(raw[start:idx])
    idx += 1  # single whitespace after maxval
    w, h = int(tokens[1]), int(tokens[2])
    return w, h, raw[idx : idx + w * h * 3]


def _write_png(png_path: Path, w: int, h: int, rgb: bytes) -> None:
    def chunk(tag: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)
    stride = w * 3
    rows = bytearray()
    for y in range(h):
        rows.append(0)
        rows.extend(rgb[y * stride : (y + 1) * stride])
    ihdr = struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0)
    png = b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr) + chunk(b"IDAT", zlib.compress(bytes(rows), 4)) + chunk(b"IEND", b"")
    png_path.write_bytes(png)


def qmp_screendump_png(sock: socket.socket, ppm_path: Path, png_path: Path) -> tuple[int, int, dict]:
    qmp_cmd(sock, "screendump", {"filename": str(ppm_path)})
    w, h, rgb = _parse_ppm(ppm_path)
    _write_png(png_path, w, h, rgb)
    # Sample ~4,800 pixels evenly for fast color/diversity stats
    step_x = max(1, w // 80)
    step_y = max(1, h // 60)
    counts: dict[tuple[int, int, int], int] = {}
    total_px = 0
    non_black = 0
    stride = w * 3
    for y in range(0, h, step_y):
        base = y * stride
        for x in range(0, w, step_x):
            off = base + x * 3
            c = (rgb[off], rgb[off + 1], rgb[off + 2])
            counts[c] = counts.get(c, 0) + 1
            total_px += 1
            if c[0] > 8 or c[1] > 8 or c[2] > 8:
                non_black += 1
    unique_colors = len(counts)
    top_rgb, top_cnt = max(counts.items(), key=lambda kv: kv[1]) if counts else ((0, 0, 0), total_px)
    dom_frac = top_cnt / max(1, total_px)
    stats = {
        "width": w,
        "height": h,
        "unique_colors": unique_colors,
        "dominant_frac": round(dom_frac, 4),
        "dominant_rgb": list(top_rgb),
        "non_black_frac": round(non_black / max(1, total_px), 4),
    }
    return w, h, stats


def prepare_win3x_backing(vhd_path: Path, manifest: list[dict], work_root: Path) -> tuple[Path, dict[str, str]]:
    """Create APFS CoW clone with USE_VBE.FLG enabled, MyMenu bypassed, and C:\\G001..G100.BAT stubs."""
    clone = work_root / "backing_win3x_vbe.vhd"
    if clone.exists():
        clone.unlink()
    r = subprocess.run(["cp", "-c", str(vhd_path), str(clone)], stderr=subprocess.DEVNULL)
    if r.returncode != 0:
        shutil.copy2(vhd_path, clone)

    img_spec = f"{clone}@@1048576"
    # Bypass MyMenu auto-launch so QEMU lands right at C:\>
    subprocess.run([MDEL, "-i", img_spec, "::RUNMENU.BAT"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    subprocess.run([MREN, "-i", img_spec, "::MYMENU/MYMENU.EXE", "MYMENU.OFF"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    # Enable VBESVGA mode inside the ephemeral test clone ONLY (never touches real VHD!)
    vbe_flg = work_root / "USE_VBE.FLG"
    vbe_flg.write_bytes(b"VBE\r\n")
    subprocess.check_call([MCOPY, "-i", img_spec, "-o", str(vbe_flg), "::/W3X/USE_VBE.FLG"], stdout=subprocess.DEVNULL)

    # Map C:\GAMES\<disp> to 8.3 short names and create C:\G001.BAT .. G999.BAT
    short_map: dict[str, str] = {}
    mdir_out = subprocess.check_output([MDIR, "-i", img_spec, "::/GAMES"], text=True, errors="replace")
    for ln in mdir_out.splitlines():
        parts = ln.split()
        if len(parts) >= 5 and parts[1] == "<DIR>":
            s83 = parts[0]
            m_long = re.search(r"\d{1,2}:\d{2}\s+(.+)$", ln)
            long_nm = m_long.group(1).strip() if m_long else s83
            short_map[long_nm.lower()] = s83

    go_dir = work_root / "go_stubs"
    go_dir.mkdir(parents=True, exist_ok=True)
    bat_files = []
    go_map: dict[str, str] = {}
    for item in manifest:
        idx = item["index"]
        s83 = item["short83"]
        p = go_dir / f"G{idx:03d}.BAT"
        # Launch pure-8.3 C:\W3X\<short83>\START.BAT directly (zero LFN / dot / special-char ambiguity!)
        p.write_bytes(f"@ECHO OFF\r\nC:\r\nCALL C:\\W3X\\{s83}\\START.BAT\r\n".encode("ascii"))
        bat_files.append(str(p))
        go_map[s83] = f"g{idx:03d}"

    subprocess.check_call([MCOPY, "-i", img_spec, "-o", *bat_files, "::/"], stdout=subprocess.DEVNULL)
    fix_fat32_fsinfo(clone)
    return clone, go_map


def test_one_game(
    item: dict,
    backing_vhd: Path,
    pack_dir: Path,
    go_cmd: str,
    out_dir: Path,
    timeout_s: float = 55.0,
) -> dict:
    short83 = item["short83"]
    title = item["title"]
    t0 = time.time()
    td = Path(tempfile.mkdtemp(prefix=f"w3x_{short83}_"))
    overlay = td / "disk.qcow2"
    qmp_sock = td / "qmp.sock"
    ppm = td / "shot.ppm"
    png_out = out_dir / f"{item['index']:03d}_{short83}.png"
    png_early = td / "early.png"

    res: dict[str, Any] = {
        "index": item["index"],
        "short83": short83,
        "title": title,
        "year": item["year"],
        "genre": item["genre"],
        "discs": item["discs"],
        "status": "ERROR",
        "reason": "",
        "screenshot": str(png_out),
        "elapsed_s": 0.0,
        "stats": {},
    }

    proc = None
    sock = None
    try:
        subprocess.check_call(
            [QEMU_IMG, "create", "-f", "qcow2", "-F", "vpc", "-b", str(backing_vhd), str(overlay)],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        env = os.environ.copy()
        env["MISTER_AO486_HOME"] = str(pack_dir)
        cmd = [
            str(QEMU_BIN),
            "-M", "pc",
            "-cpu", "486,-vme,-pse",
            "-m", "64",
            "-vga", "std",
            "-display", "none",
            "-audiodev", "none,id=aud0",
            "-device", "sb16,audiodev=aud0,irq=7,dma=1,dma16=5",
            "-device", "adlib,audiodev=aud0",
            "-drive", f"file={overlay},format=qcow2,if=ide,index=0,media=disk",
            "-drive", "if=ide,index=2,media=cdrom",
            "-boot", "c",
            "-qmp", f"unix:{qmp_sock},server,nowait",
            "-no-reboot",
        ]
        proc = subprocess.Popen(cmd, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        sock = qmp_connect(qmp_sock, timeout=15.0)

        # 1. Wait for DOS prompt (CONFIG.SYS MENUDEFAULT=WIN3X,1 auto-selects after 1s; press Enter to speed up)
        time.sleep(2.5)
        qmp_send_key(sock, "ret")
        time.sleep(3.5)

        # 2. Launch game stub (e.g. "g001\n")
        qmp_type(sock, go_cmd + "\n")
        time.sleep(2.5)

        # 3. Poll until Windows 3.1 enters graphics mode (640x480+) and game renders
        w, h, st = qmp_screendump_png(sock, ppm, png_early)
        entered_win = False
        win_enter_t = 0.0
        best_stats = st
        best_score = -1.0
        deadline = time.time() + timeout_s
        dos_nudges = 0
        win_nudges = 0
        while time.time() < deadline:
            time.sleep(2.5)
            w, h, st = qmp_screendump_png(sock, ppm, png_early)
            is_gfx_mode = (w >= 640 and h >= 480) or (w == 640 and h == 400 and st["unique_colors"] >= 6)
            if is_gfx_mode:
                if not entered_win:
                    entered_win = True
                    win_enter_t = time.time()
                    # Give game time to initialize inside Windows 3.1
                    time.sleep(6.0)
                    w, h, st = qmp_screendump_png(sock, ppm, png_early)
                # Score visual richness: prefer diverse non-blank SVGA screen
                score = st["unique_colors"] * (1.0 - min(0.99, st["dominant_frac"]))
                if score > best_score:
                    best_score = score
                    best_stats = st
                    shutil.copy2(png_early, png_out)
                # If we already have a rich rendered game frame (>= 18 unique colors, < 90% single color), settle briefly & capture final
                if st["unique_colors"] >= 18 and st["dominant_frac"] < 0.90:
                    time.sleep(3.0)
                    w2, h2, st2 = qmp_screendump_png(sock, ppm, png_early)
                    if (w2 >= 640 and h2 >= 480) or (w2 == 640 and h2 == 400):
                        score2 = st2["unique_colors"] * (1.0 - min(0.99, st2["dominant_frac"]))
                        if score2 >= best_score * 0.8:
                            best_stats = st2
                            shutil.copy2(png_early, png_out)
                    break
                # Nudge modal OK / Yes / 16-color warning / intro video periodically across the timeout
                if win_nudges < 6 and time.time() > win_enter_t + 8.0 + win_nudges * 7.0:
                    if win_nudges in (1, 4):
                        qmp_send_key(sock, "y")
                    elif win_nudges == 2:
                        qmp_send_key(sock, "spc")
                    else:
                        qmp_send_key(sock, "ret")
                    win_nudges += 1
                    time.sleep(2.0)
            else:
                # Still in DOS text mode (CHOICE menu OR `pause` "Press any key..."): send single '1' (no newline!)
                if not entered_win and dos_nudges < 4:
                    qmp_send_key(sock, "1" if dos_nudges < 2 else "spc")
                    dos_nudges += 1

        if not png_out.exists() and png_early.exists():
            shutil.copy2(png_early, png_out)
            best_stats = st

        res["stats"] = best_stats
        bw, bh = best_stats.get("width", 0), best_stats.get("height", 0)
        uc = best_stats.get("unique_colors", 0)
        df = best_stats.get("dominant_frac", 1.0)
        if ((bw >= 640 and bh >= 480) or (bw == 640 and bh == 400)) and uc >= 10 and df < 0.95:
            res["status"] = "PASS_WIN3X"
            res["reason"] = f"{bw}x{bh} {uc} colors (dom {df:.2f})"
        elif bw >= 640 and bh >= 480:
            res["status"] = "WARN_LOW_GFX"
            res["reason"] = f"Win3.1 {bw}x{bh} but low diversity ({uc} colors, dom {df:.2f})"
        else:
            res["status"] = "FAIL_NO_WIN"
            res["reason"] = f"Stuck in {bw}x{bh} ({uc} colors)"
    except Exception as exc:
        res["status"] = "ERROR"
        res["reason"] = str(exc)
    finally:
        if sock:
            try:
                qmp_cmd(sock, "quit")
                sock.close()
            except Exception:
                pass
        if proc:
            try:
                proc.terminate()
                proc.wait(timeout=3)
            except Exception:
                proc.kill()
        shutil.rmtree(td, ignore_errors=True)
        res["elapsed_s"] = round(time.time() - t0, 1)
    return res


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--pack-dir", required=True)
    ap.add_argument("--vhd", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--workers", type=int, default=4)
    ap.add_argument("--timeout", type=float, default=55.0)
    ap.add_argument("--filter", default="")
    args = ap.parse_args()

    pack_dir = Path(args.pack_dir)
    vhd_path = Path(args.vhd)
    out_dir = Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)
    manifest = json.loads((pack_dir / "manifest.json").read_text())
    if args.filter:
        pat = re.compile(args.filter, re.I)
        manifest = [m for m in manifest if pat.search(m["title"]) or pat.search(m["short83"])]

    work_root = out_dir / "_work"
    work_root.mkdir(parents=True, exist_ok=True)
    print(f"Preparing zero-copy VBE test backing for {len(manifest)} games...", flush=True)
    backing, go_map = prepare_win3x_backing(vhd_path, manifest, work_root)

    results: list[dict] = []
    with ThreadPoolExecutor(max_workers=args.workers) as ex:
        futs = {
            ex.submit(test_one_game, item, backing, pack_dir, go_map[item["short83"]], out_dir, args.timeout): item
            for item in manifest
        }
        for fut in as_completed(futs):
            r = fut.result()
            results.append(r)
            print(f"  [{len(results):3d}/{len(manifest)}] {r['status']:12s} ({r['elapsed_s']:4.1f}s) {r['title']} — {r['reason']}", flush=True)

    results.sort(key=lambda x: x["index"])
    (out_dir / "report.json").write_text(json.dumps(results, indent=2))
    # Cleanup backing CoW clone
    try:
        backing.unlink()
    except OSError:
        pass
    passed = sum(1 for r in results if r["status"] == "PASS_WIN3X")
    warned = sum(1 for r in results if r["status"] == "WARN_LOW_GFX")
    failed = len(results) - passed - warned
    print(f"\nSUMMARY: PASS={passed} WARN={warned} FAIL={failed} / {len(results)}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

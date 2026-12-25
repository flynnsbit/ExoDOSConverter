"""Master 1990s BBS / TheDraw ANSI Art Studio for MiSTer / MyMenu.

Combines:
1. Authentic 1990s TheDraw (.TDF) binary font engine — loads all 66 real
   Color/Block .TDF fonts bundled inside data/mister/distro.zip.
2. Multi-layer compositional DOS VGA scene synthesizer (atmospheric
   ░▒▓█ backdrops + procedural midground horizons + high-craft CP437 hero
   artworks + ACiD/iCE framing & lighting) driven by each game's Title,
   Notes, Genre, Series, Developer, and Year.
3. Optional AI Master ANSI Artist (Antigravity CLI subscription + Nano Banana,
   Gemini API, or local OpenAI-compatible LLM) with automatic eXoDOS box-art
   guidance and artwork-matched TheDraw typography.

Pure Python stdlib (plus Pillow when mastering AI illustrations).
"""

from __future__ import annotations

import base64
import hashlib
import io
import json
import os
import re
import shutil
import struct
import subprocess
import sys
import textwrap
import time
import urllib.error
import urllib.request
import zipfile
from dataclasses import dataclass
from typing import Any


_ESC = "\x1b["
_RESET = _ESC + "0m"
_DOS_TO_ANSI = (0, 4, 2, 6, 1, 5, 3, 7)

# Safe pure-CP437 character set whitelist for AI/procedural art
_CP437_SAFE_FALLBACK = {
    "\u2018": "'", "\u2019": "'", "\u201c": '"', "\u201d": '"',
    "\u2013": "-", "\u2014": "-", "\u2026": "...",
    "\u25aa": "■", "\u25ab": "■", "\u25cf": "●", "\u25cb": "○",
    "\u25b2": "▲", "\u25bc": "▼", "\u25ba": ">", "\u25c4": "<",
}


def _clean_cp437_char(ch: str) -> str:
    if not ch:
        return " "
    ch = _CP437_SAFE_FALLBACK.get(ch, ch)
    if ch in ("●", "○", "▲", "▼"):
        return {"●": "■", "○": "o", "▲": "▀", "▼": "▄"}[ch]
    try:
        b = ch.encode("cp437")
        if len(b) == 1 and b[0] >= 0x20:
            return ch
    except UnicodeEncodeError:
        pass
    return " "


def _game_slug(title: str, dosname: str = "") -> str:
    base = (dosname or title or "game").strip().lower()
    base = re.sub(r"[^a-z0-9]+", "_", base).strip("_")
    return base[:64] or "game"


def default_ai_cache_dir() -> str:
    env_dir = (
        os.environ.get("EXODOS_AI_ANSI_CACHE", "").strip()
        or os.environ.get("MISTER_AI_ANSI_CACHE", "").strip()
    )
    if env_dir:
        return env_dir
    if sys.platform == "win32":
        base = os.environ.get("LOCALAPPDATA") or os.path.expanduser("~\\AppData\\Local")
        return os.path.join(base, "eXoDOS Toolkit", "ai_ansi_cache")
    if sys.platform == "darwin":
        primary = os.path.expanduser("~/Library/Application Support/eXoDOS Toolkit/ai_ansi_cache")
        legacy = os.path.expanduser("~/Library/Application Support/MisterDOSPack/ai_ansi_cache")
        if not os.path.exists(primary) and os.path.exists(legacy):
            return legacy
        return primary
    return os.path.expanduser("~/.cache/exodos-toolkit/ai_ansi_cache")


# =============================================================================
# 1. Authentic 1990s TheDraw (.TDF) Binary Font Engine
# =============================================================================

@dataclass
class TdfGlyph:
    width: int
    height: int
    rows: list[list[tuple[str, int]]]  # each cell = (cp437_char, vga_attr_byte)


@dataclass
class TdfFont:
    name: str
    font_type: int  # 0=Outline, 1=Block, 2=Color
    spacing: int
    glyphs: dict[int, TdfGlyph]  # ASCII code -> TdfGlyph
    sample_height: int


_TDF_CACHE: dict[str, dict[str, TdfFont]] = {}


def _locate_distro_zip() -> str | None:
    here = os.path.dirname(os.path.abspath(__file__))
    candidates = [
        os.path.join(here, "data", "mister", "distro.zip"),
        os.path.expanduser("~/Projects/ExoDOSConverter/data/mister/distro.zip"),
    ]
    for p in candidates:
        if os.path.isfile(p):
            return p
    return None


def _parse_tdf_bytes(data: bytes) -> list[TdfFont]:
    if not data.lower().startswith(b"\x13thedraw fonts file\x1a"):
        return []
    fonts: list[TdfFont] = []
    pos = 20
    n = len(data)
    while pos + 213 <= n:
        if data[pos : pos + 4] != b"\x55\xaa\x00\xff":
            break
        nlen = min(data[pos + 4], 12)
        name = data[pos + 5 : pos + 5 + nlen].decode("cp437", errors="replace").strip("\x00 ").strip()
        ftype = data[pos + 21]
        spacing = max(0, min(data[pos + 22], 2))
        bsize = struct.unpack_from("<H", data, pos + 23)[0]
        offsets = struct.unpack_from("<94H", data, pos + 25)
        gdata = data[pos + 213 : pos + 213 + bsize]
        pos += 213 + bsize

        # Outline fonts (type 0) use placeholder tokens A-O; skip unless needed, keep Block(1) & Color(2)
        if ftype not in (1, 2):
            continue

        glyphs: dict[int, TdfGlyph] = {}
        max_h = 0
        for idx, ofs in enumerate(offsets):
            if ofs == 0xFFFF or ofs + 2 >= len(gdata):
                continue
            ascii_code = 33 + idx
            gw = gdata[ofs]
            gh = gdata[ofs + 1]
            if gw == 0 or gh == 0 or gw > 30 or gh > 14:
                continue
            rows: list[list[tuple[str, int]]] = [[]]
            i = ofs + 2
            end_g = len(gdata)
            while i < end_g:
                ch_b = gdata[i]
                i += 1
                if ch_b == 0:
                    break
                if ch_b == 13:
                    rows.append([])
                    continue
                if ftype == 2:
                    if i >= end_g:
                        break
                    attr = gdata[i]
                    i += 1
                else:
                    attr = 0x0F
                # Filter control bytes; decode CP437
                ch_s = bytes([ch_b]).decode("cp437", errors="replace") if ch_b >= 0x20 else " "
                rows[-1].append((ch_s, attr))
            if rows and any(rows):
                glyphs[ascii_code] = TdfGlyph(width=gw, height=len(rows), rows=rows)
                if len(rows) > max_h:
                    max_h = len(rows)

        if glyphs and name:
            fonts.append(TdfFont(name=name, font_type=ftype, spacing=spacing, glyphs=glyphs, sample_height=max_h))
    return fonts


def load_tdf_fonts(distro_zip: str | None = None) -> dict[str, TdfFont]:
    zpath = distro_zip or _locate_distro_zip()
    if not zpath or not os.path.isfile(zpath):
        return {}
    if zpath in _TDF_CACHE:
        return _TDF_CACHE[zpath]
    catalog: dict[str, TdfFont] = {}
    try:
        with zipfile.ZipFile(zpath, "r") as zf:
            for member in sorted(zf.namelist()):
                if member.upper().endswith(".TDF"):
                    for font in _parse_tdf_bytes(zf.read(member)):
                        key = font.name
                        if key not in catalog:
                            catalog[key] = font
    except Exception:
        return {}
    _TDF_CACHE[zpath] = catalog
    return catalog


def measure_tdf_word(font: TdfFont, text: str, tighten: int = 0) -> tuple[int, int]:
    sp = max(0, font.spacing - tighten)
    total_w = 0
    max_h = 0
    for idx, ch in enumerate(text):
        if ch == " ":
            total_w += 3
            continue
        g = font.glyphs.get(ord(ch)) or font.glyphs.get(ord(ch.upper())) or font.glyphs.get(ord(ch.lower()))
        if not g:
            total_w += 3
            continue
        total_w += g.width + (sp if idx < len(text) - 1 else 0)
        if g.height > max_h:
            max_h = g.height
    return total_w, max_h


# =============================================================================
# 2. 80x25 CP437 iCE-Color Canvas & Compositor
# =============================================================================

class AnsiCanvas:
    def __init__(self, w: int = 80, h: int = 25):
        self.w = w
        self.h = h
        self.cells: list[list[tuple[str, int, int]]] = [[(" ", 7, 0) for _ in range(w)] for _ in range(h)]

    def put(self, x: int, y: int, ch: str, fg: int = 7, bg: int = 0):
        if 0 <= x < self.w and 0 <= y < self.h:
            self.cells[y][x] = (_clean_cp437_char(ch), fg & 0x0F, bg & 0x0F)

    def get(self, x: int, y: int) -> tuple[str, int, int]:
        if 0 <= x < self.w and 0 <= y < self.h:
            return self.cells[y][x]
        return (" ", 7, 0)

    def rect(self, x: int, y: int, w: int, h: int, ch: str = " ", fg: int = 7, bg: int = 0):
        for j in range(h):
            for i in range(w):
                self.put(x + i, y + j, ch, fg, bg)

    def text(self, x: int, y: int, s: str, fg: int = 7, bg: int = 0, keep_bg: bool = False):
        for i, ch in enumerate(s):
            if 0 <= x + i < self.w and 0 <= y < self.h:
                bg_use = self.cells[y][x + i][2] if keep_bg else bg
                self.put(x + i, y, ch, fg, bg_use)

    def box(self, x: int, y: int, w: int, h: int, fg: int = 15, bg: int = 0, double: bool = False):
        tl, tr, bl, br, hz, vt = ("╔", "╗", "╚", "╝", "═", "║") if double else ("┌", "┐", "└", "┘", "─", "│")
        self.put(x, y, tl, fg, bg)
        self.put(x + w - 1, y, tr, fg, bg)
        self.put(x, y + h - 1, bl, fg, bg)
        self.put(x + w - 1, y + h - 1, br, fg, bg)
        for i in range(1, w - 1):
            self.put(x + i, y, hz, fg, bg)
            self.put(x + i, y + h - 1, hz, fg, bg)
        for j in range(1, h - 1):
            self.put(x, y + j, vt, fg, bg)
            self.put(x + w - 1, y + j, vt, fg, bg)

    def stamp(self, ox: int, oy: int, rows: list[str], pmap: dict[str, tuple[str, int, int]], transparent_bg: bool = True):
        for ry, line in enumerate(rows):
            for rx, sym in enumerate(line):
                if sym in pmap:
                    ch, fg, bg = pmap[sym]
                    tx, ty = ox + rx, oy + ry
                    if 0 <= tx < self.w and 0 <= ty < self.h:
                        if transparent_bg and bg < 0:
                            bg = self.cells[ty][tx][2]
                        self.put(tx, ty, ch, fg, max(0, bg))

    def draw_tdf_word(
        self,
        font: TdfFont,
        ox: int,
        oy: int,
        text: str,
        *,
        tighten: int = 0,
        block_gradient: list[tuple[int, int]] | None = None,
        add_shadow: bool = True,
        clip_x1: int = 40,
    ):
        """Render a genuine TheDraw .TDF word cleanly over an atmospheric backdrop."""
        sp = max(0, font.spacing - tighten)
        cx = ox

        # Pass 1: Soft dark drop shadow (+1,+1) so text POPS off rich backgrounds!
        if add_shadow:
            sx = ox
            for idx, ch in enumerate(text):
                if ch == " ":
                    sx += 3
                    continue
                g = font.glyphs.get(ord(ch)) or font.glyphs.get(ord(ch.upper())) or font.glyphs.get(ord(ch.lower()))
                if not g:
                    sx += 3
                    continue
                for ry, row in enumerate(g.rows):
                    for rx, (gch, attr) in enumerate(row):
                        if gch != " " and (sx + rx + 1) < clip_x1:
                            self.put(sx + rx + 1, oy + ry + 1, "░", 8, 0)
                sx += g.width + (sp if idx < len(text) - 1 else 0)

        # Pass 2: Real .TDF glyph foreground/background
        for idx, ch in enumerate(text):
            if ch == " ":
                cx += 3
                continue
            g = font.glyphs.get(ord(ch)) or font.glyphs.get(ord(ch.upper())) or font.glyphs.get(ord(ch.lower()))
            if not g:
                cx += 3
                continue
            for ry, row in enumerate(g.rows):
                for rx, (gch, attr) in enumerate(row):
                    tx, ty = cx + rx, oy + ry
                    if tx < 0 or tx >= clip_x1 or ty < 0 or ty >= self.h:
                        continue
                    if gch == " " and (attr >> 4) == 0:
                        continue  # Transparent space preserves atmospheric sky!
                    if font.font_type == 1 and block_gradient:
                        gi = int(ry * len(block_gradient) / max(1, g.height))
                        fg, bg = block_gradient[min(gi, len(block_gradient) - 1)]
                        if gch == " ":
                            continue
                        # Preserve existing bg on half-blocks if gradient bg is 0
                        if bg == 0 and gch in ("▀", "▄", "▌", "▐", "░", "▒"):
                            bg = self.cells[ty][tx][2]
                        self.put(tx, ty, gch, fg, bg)
                    else:
                        fg = attr & 0x0F
                        bg = (attr >> 4) & 0x0F
                        if bg == 0 and gch in ("▀", "▄", "▌", "▐", "░", "▒", "·", "."):
                            bg = self.cells[ty][tx][2]
                        self.put(tx, ty, gch, fg, bg)
            cx += g.width + (sp if idx < len(text) - 1 else 0)

    def encode_msdos_ansi(self) -> bytes:
        prefix = f"{_ESC}?7h{_ESC}40m{_ESC}2J{_ESC}H"
        parts: list[str] = []
        cf, cb = -1, -1
        for y in range(self.h):
            row_parts: list[str] = []
            for x in range(self.w):
                ch, fg, bg = self.cells[y][x]
                if fg != cf or bg != cb:
                    codes = ["0"]
                    if fg & 8:
                        codes.append("1")
                    if bg & 8:
                        codes.append("5")
                    codes.append(str(30 + _DOS_TO_ANSI[fg & 7]))
                    codes.append(str(40 + _DOS_TO_ANSI[bg & 7]))
                    row_parts.append("\x1b[" + ";".join(codes) + "m")
                    cf, cb = fg, bg
                row_parts.append(ch)
            row_str = "".join(row_parts)
            if y == 0:
                row_str = prefix + row_str
            parts.append(row_str)
            # 80-col auto-wrap: emit no CRLF on exact 80-col rows
            if self.w != 80 and y < self.h - 1:
                parts.append("\r\n")
        parts.append(_RESET)
        return "".join(parts).encode("cp437", errors="replace")


# =============================================================================
# 3. Compositional 1990s Scene Themes & Layered Generators
# =============================================================================

# Curated theme definitions mapping semantic worlds -> verified bundled 1990s .TDF fonts
# (both color-matched Color fonts AND adaptive-gradient Block fonts like 3D-Fade, Medieval,
# Hobbes, Raster, SmallRounded, ThickOutline, Shadow so titles always harmonize with the art).
_THEMES: dict[str, dict[str, Any]] = {
    "hellfire": {
        "fonts": ["BrainDmgRed", "NemesisWHQ", "Mechanical", "Shadow", "Hobbes", "SmallRounded"],
        "gradient": [(14, 0), (12, 4), (4, 0), (4, 0), (8, 0)],
        "sky": "hellfire",
        "midground": "volcanic_peaks",
        "hero": "demon_skull",
        "frame_fg": 12, "frame_dim": 4, "spec_bg": 4, "accent_fg": 14,
    },
    "horror_blood": {
        "fonts": ["BrainDmgRed", "NemesisWHQ", "Shadow", "Hobbes", "SmallRounded"],
        "gradient": [(12, 0), (12, 4), (4, 0), (4, 0), (8, 0)],
        "sky": "blood_mist",
        "midground": "none",
        "hero": "blood_hand",
        "frame_fg": 12, "frame_dim": 4, "spec_bg": 4, "accent_fg": 12,
    },
    "gothic_mystery": {
        "fonts": ["BrainDmgPpl", "Medieval", "Hobbes", "Shadow", "SmallRounded"],
        "gradient": [(15, 0), (13, 5), (5, 1), (1, 0), (8, 0)],
        "sky": "gothic_storm",
        "midground": "gothic_mansion",
        "hero": "arcane_key",
        "frame_fg": 13, "frame_dim": 5, "spec_bg": 5, "accent_fg": 14,
    },
    "space_opera": {
        "fonts": ["BrainDmgCyn", "Cardinals Bl", "Mechanical", "SmallRounded", "Hobbes", "Shadow"],
        "gradient": [(15, 0), (11, 0), (11, 3), (3, 1), (9, 0)],
        "sky": "cosmic_nebula",
        "midground": "ringed_world",
        "hero": "starfighter",
        "frame_fg": 11, "frame_dim": 3, "spec_bg": 1, "accent_fg": 11,
    },
    "pirate_adventure": {
        "fonts": ["BrainDmgPpl", "Cardinals Bl", "Hobbes", "Blocktronics", "SmallRounded"],
        "gradient": [(13, 0), (13, 5), (11, 3), (3, 1), (1, 0)],
        "sky": "moonlit_ocean",
        "midground": "tropical_cove",
        "hero": "pirate_skull",
        "frame_fg": 11, "frame_dim": 5, "spec_bg": 1, "accent_fg": 14,
    },
    "cyber_action": {
        "fonts": ["Mechanical", "BrainDmgOrg", "Hobbes", "Shadow", "SmallRounded"],
        "gradient": [(15, 0), (14, 6), (12, 4), (4, 0), (8, 0)],
        "sky": "cyber_grid",
        "midground": "cyber_skyline",
        "hero": "cyber_visor",
        "frame_fg": 14, "frame_dim": 6, "spec_bg": 1, "accent_fg": 14,
    },
    "metropolis_sim": {
        "fonts": ["Mechanical", "Cardinals Bl", "BrainDmgBlu", "SmallRounded", "Hobbes"],
        "gradient": [(15, 0), (11, 3), (3, 1), (9, 1), (1, 0)],
        "sky": "metropolis_dusk",
        "midground": "city_skyline",
        "hero": "city_bridge",
        "frame_fg": 11, "frame_dim": 3, "spec_bg": 1, "accent_fg": 14,
    },
    "fantasy_rpg": {
        "fonts": ["Medieval", "BrainDmgOrg", "Blocktronics", "Hobbes", "Shadow"],
        "gradient": [(15, 0), (14, 6), (6, 4), (4, 0), (8, 0)],
        "sky": "arcane_void",
        "midground": "castle_battlements",
        "hero": "dragon_sword",
        "frame_fg": 14, "frame_dim": 6, "spec_bg": 1, "accent_fg": 14,
    },
    "desert_strategy": {
        "fonts": ["BrainDmgOrg", "BrainDmgBrn", "Mechanical", "Amazon Silve", "ThickOutline", "3D-Fade", "Hobbes", "FBR Silver"],
        "gradient": [(14, 0), (14, 6), (6, 0), (4, 0), (8, 0)],
        "sky": "desert_sunset",
        "midground": "desert_dunes",
        "hero": "battle_tank",
        "frame_fg": 14, "frame_dim": 6, "spec_bg": 1, "accent_fg": 14,
    },
    "tactical_war": {
        "fonts": ["Amazon Green", "BrainDmgGrn", "Mechanical", "3D-Fade", "Raster", "Hobbes", "FBR Green"],
        "gradient": [(15, 0), (10, 2), (2, 0), (14, 6), (6, 0)],
        "sky": "tactical_crt",
        "midground": "radar_horizon",
        "hero": "battle_tank",
        "frame_fg": 10, "frame_dim": 2, "spec_bg": 1, "accent_fg": 10,
    },
    "turbo_racing": {
        "fonts": ["Amazon Red", "BrainDmgRed", "Raster", "3D-Fade", "Shadow", "Hobbes", "FBR Red"],
        "gradient": [(15, 0), (14, 0), (12, 4), (4, 0), (8, 0)],
        "sky": "sunset_highway",
        "midground": "highway_horizon",
        "hero": "turbo_car",
        "frame_fg": 12, "frame_dim": 6, "spec_bg": 1, "accent_fg": 14,
    },
    "arcade_neon": {
        "fonts": ["Amazon Green", "BrainDmgCyn", "ColorRounded", "SmallRounded", "3D-Fade", "Hobbes", "FBR Green"],
        "gradient": [(14, 0), (10, 2), (11, 3), (9, 1), (1, 0)],
        "sky": "emerald_canopy",
        "midground": "arcade_horizon",
        "hero": "arcade_hero",
        "frame_fg": 10, "frame_dim": 3, "spec_bg": 1, "accent_fg": 14,
    },
}


def _classify_theme(title: str, notes: str, genres: list[str], series: str) -> str:
    t = (title or "").lower()
    # Pass 1: Match strong title/series identity FIRST before description text!
    title_ser = t + " " + (series or "").lower()
    if any(k in title_ser for k in ("monkey island", "pirate", "caribbean", "cutthroat", "redhook")):
        return "pirate_adventure"
    if any(k in title_ser for k in ("blood", "splatter", "alone in the dark", "gabriel knight", "phantasmagoria")):
        return "horror_blood"
    if any(k in title_ser for k in ("7th guest", "11th hour", "stauf", "maniac mansion", "myst")):
        return "gothic_mystery"
    if any(k in title_ser for k in ("doom", "heretic", "hexen", "quake", "hell")):
        return "hellfire"
    if any(k in title_ser for k in ("simcity", "tycoon", "railroad", "transport", "theme park", "caesar")):
        return "metropolis_sim"
    if any(k in title_ser for k in ("duke", "cyber", "system shock", "syndicate", "crusader")):
        return "cyber_action"
    if any(k in title_ser for k in ("dune", "arrakis", "pharaoh", "egypt", "desert")):
        return "desert_strategy"
    if any(k in title_ser for k in ("wing commander", "privateer", "star control", "x-wing", "tie fighter", "orion", "descent", "star wars", "dark forces")):
        return "space_opera"
    if any(k in title_ser for k in ("ultima", "wizardry", "might and magic", "elder scrolls", "daggerfall", "arena", "lands of lore", "eye of the beholder", "quest for glory")):
        return "fantasy_rpg"

    # Pass 2: Full semantic match across notes + genres
    blob = " ".join([t, (notes or "")[:350].lower(), (series or "").lower()] + [g.lower() for g in genres])
    if any(k in blob for k in ("pirate", "caribbean", "galleon", "buccaneer")):
        return "pirate_adventure"
    if any(k in blob for k in ("mansion", "haunted", "mystery", "vampire", "occult", "ghost")):
        return "gothic_mystery"
    if any(k in blob for k in ("mars", "phobos", "deimos", "hell", "demon")):
        return "hellfire"
    if any(k in blob for k in ("metropolis", "skyscraper", "city", "mayor", "simulation")):
        return "metropolis_sim"
    if any(k in blob for k in ("desert", "pyramid", "egypt", "sandworm")):
        return "desert_strategy"
    if any(k in blob for k in ("cyberpunk", "futuristic", "mech", "cyborg")):
        return "cyber_action"
    if any(k in blob for k in ("space", "galaxy", "planet", "starship", "hyperspace", "alien")):
        return "space_opera"
    if any(k in blob for k in ("racing", "rally", "indy", "grand prix", "formula", "nascar", "driving")):
        return "turbo_racing"
    if any(k in blob for k in ("role-playing", "rpg", "wizard", "dragon", "dungeon", "sword", "kingdom", "magic")):
        return "fantasy_rpg"
    if any(k in blob for k in ("strategy", "tactical", "command", "conquer", "x-com", "civilization", "war", "tank")):
        return "tactical_war"
    if any(k in blob for k in ("shooter", "fps", "wolfenstein", "combat")):
        return "hellfire"
    if any(k in blob for k in ("adventure", "quest", "sierra", "puzzle")):
        return "gothic_mystery"
    return "arcade_neon"


def _det_hash(s: str) -> int:
    return int(hashlib.md5(s.encode("utf-8", errors="ignore")).hexdigest()[:8], 16)


# --- Layer 1: Full-Bleed Atmospheric Backdrops (cols 0..39, rows 0..24) ------

def _draw_atmosphere(c: AnsiCanvas, style: str, seed: int):
    W, H = 40, 25

    def sprinkle_stars(density: int, colors: tuple[int, ...], y_max: int = 16):
        glyphs = ("·", "·", "*", "+", ".")
        for k in range(density):
            h = (seed * 31 + k * 9973) & 0xFFFFFFFF
            sx = h % W
            sy = (h >> 8) % y_max
            ch = glyphs[(h >> 16) % len(glyphs)]
            col = colors[(h >> 20) % len(colors)]
            c.put(sx, sy, ch, col, 0)

    if style == "hellfire":
        # Rising volcanic ember gradient from bottom!
        bands = [
            (24, "█", 14, 12), (23, "▓", 14, 12), (22, "▒", 12, 4),
            (21, "█", 4, 0),   (20, "▓", 4, 0),   (19, "▒", 4, 0),
            (18, "░", 4, 0),   (17, "░", 4, 0),
        ]
        for y, ch, fg, bg in bands:
            for x in range(W):
                # Subtle organic flame wave
                dy = ((x * 7 + seed) % 3) - 1
                if 15 <= y + dy < H:
                    c.put(x, y + dy, ch, fg, bg)
        sprinkle_stars(18, (12, 14, 4), y_max=17)

    elif style == "blood_mist":
        for y in range(18, 25):
            ch, fg, bg = [
                ("░", 4, 0), ("░", 4, 0), ("▒", 4, 0), ("▒", 4, 0),
                ("▓", 4, 0), ("█", 4, 0), ("▓", 12, 4),
            ][y - 18]
            for x in range(W):
                c.put(x, y, ch, fg, bg)
        # Subtle dark red vertical rain streaks
        for k in range(14):
            rx = (seed + k * 13) % W
            ry = (seed + k * 7) % 16
            c.put(rx, ry, "│", 4, 0)

    elif style == "cosmic_nebula":
        # Diagonal violet/cobalt nebula cloud across deep space
        for y in range(H):
            for x in range(W):
                diag = abs((x - 20) * 0.6 + (y - 12) * 1.4 + ((seed % 5) - 2))
                if diag < 2.2:
                    c.put(x, y, "▒", 5, 1)
                elif diag < 4.5:
                    c.put(x, y, "░", 1, 0)
                elif diag < 6.0 and (x + y) % 2 == 0:
                    c.put(x, y, "░", 5, 0)
        sprinkle_stars(34, (15, 11, 14, 9, 7), y_max=22)

    elif style == "moonlit_ocean":
        # Deep indigo sky fading to midnight water horizon at row 18
        for y in range(15, 19):
            ch = "░" if y < 17 else "▒"
            for x in range(W):
                c.put(x, y, ch, 1, 0)
        for y in range(19, 25):
            for x in range(W):
                wave = "~" if (x + y * 3 + seed) % 5 == 0 else ("▓" if y < 21 else "▒")
                fg = 11 if (abs(x - 31) < (y - 17) and (x + y) % 2 == 0) else (3 if y < 22 else 9)
                c.put(x, y, wave, fg, 1)
        sprinkle_stars(22, (15, 11, 7), y_max=15)
        # Glowing moon in upper-right sky
        for ry, row in enumerate([" ▄██▄ ", "██████", "▀████▀"]):
            for rx, ch in enumerate(row):
                if ch != " ":
                    c.put(31 + rx, 9 + ry, ch, 14 if ry != 1 else 15, 0)

    elif style == "gothic_storm":
        for y in range(15, 25):
            ch = "░" if y < 19 else ("▒" if y < 22 else "▓")
            fg = 5 if y < 20 else 1
            for x in range(W):
                c.put(x, y, ch, fg, 0)
        # Dramatic jagged lightning bolt down left or right sky!
        lx = 33 if (seed % 2 == 0) else 5
        for ly in range(2, 16):
            c.put(lx, ly, "▓" if ly % 2 == 0 else "█", 14 if ly < 9 else 15, 0)
            if ly % 3 == 0:
                lx += -1 if lx > 20 else 1
        sprinkle_stars(12, (13, 7), y_max=14)

    elif style == "cyber_grid":
        # Neon magenta/cyan horizon + perspective retro grid floor (rows 17..24)
        for x in range(W):
            c.put(x, 16, "═", 13, 0)
            c.put(x, 15, "░", 5, 0)
        for y in range(17, 25):
            for x in range(W):
                is_h = (y in (17, 19, 22, 24))
                # Converging perspective verticals from center x=20
                slope = (x - 20)
                is_v = (abs(slope) % max(2, (y - 14) // 2 + 2) == 0)
                if is_h and is_v:
                    c.put(x, y, "┼", 11, 1)
                elif is_h:
                    c.put(x, y, "─", 3, 1)
                elif is_v:
                    c.put(x, y, "│", 9, 1)
                else:
                    c.put(x, y, " ", 9, 1)
        sprinkle_stars(20, (11, 13, 15), y_max=14)

    elif style == "metropolis_dusk":
        for y in range(0, 12):
            if y >= 7:
                for x in range(W):
                    c.put(x, y, "░", 1, 0)
        for y in range(12, 18):
            for x in range(W):
                c.put(x, y, "▒" if y > 14 else "░", 3 if y > 15 else 1, 0)
        for y in range(18, 25):
            for x in range(W):
                c.put(x, y, "▓" if y < 21 else "▒", 9, 1)
        sprinkle_stars(16, (15, 11, 14), y_max=9)

    elif style == "arcane_void":
        # Subtle diagonal diamond arcane pattern in deep purple/blue
        for y in range(H):
            for x in range(W):
                if (x + y) % 8 == 0 or (x - y) % 8 == 0:
                    c.put(x, y, "░", 5 if y > 12 else 1, 0)
        for y in range(19, 25):
            for x in range(W):
                c.put(x, y, "▒" if y < 22 else "▓", 5 if y < 23 else 13, 1 if y < 22 else 5)
        sprinkle_stars(20, (14, 13, 15), y_max=19)

    elif style == "desert_sunset":
        # Rich banded sunset sky (rows 11..18) + amber dunes (rows 19..24)
        sky_bands = [(12, "░", 4, 0), (13, "▒", 4, 0), (14, "▓", 12, 4), (15, "▒", 14, 12), (16, "▓", 14, 6)]
        for y, ch, fg, bg in sky_bands:
            for x in range(W):
                c.put(x, y, ch, fg, bg)
        # Glowing desert sun on horizon
        for ry, row in enumerate(["  ▄▄▄▄  ", "▄██████▄", "████████"]):
            for rx, ch in enumerate(row):
                if ch != " ":
                    c.put(16 + rx, 13 + ry, ch, 14 if ry > 0 else 15, 4 if ry == 0 else 6)
        for y in range(17, 25):
            for x in range(W):
                crest = 18 + int(((x + seed) % 12 < 6))
                if y >= crest:
                    c.put(x, y, "▓" if y < 21 else "▒", 6 if y < 22 else 4, 0)

    elif style == "tactical_crt":
        # Classic green-phosphor military radar & grid
        for y in range(H):
            for x in range(W):
                if y % 4 == 0 and x % 6 == 0:
                    c.put(x, y, "┼", 2, 0)
                elif y % 4 == 0:
                    c.put(x, y, "─", 2, 0)
                elif x % 6 == 0:
                    c.put(x, y, "│", 2, 0)
        for y in range(20, 25):
            for x in range(W):
                c.put(x, y, "░" if y < 22 else "▒", 2, 0)

    elif style == "sunset_highway":
        for y, ch, fg, bg in [(11, "░", 5, 0), (12, "▒", 4, 0), (13, "▓", 12, 4), (14, "▒", 14, 12), (15, "█", 14, 6)]:
            for x in range(W):
                c.put(x, y, ch, fg, bg)
        # Converging highway asphalt (rows 16..24)
        for y in range(16, 25):
            half = 3 + (y - 16) * 2
            for x in range(W):
                dist = abs(x - 20)
                if dist == half:
                    c.put(x, y, "█", 14, 0)
                elif dist < half:
                    c.put(x, y, "│" if (dist == 0 and y % 2 == 0) else "░", 15 if dist == 0 else 8, 0)
                else:
                    c.put(x, y, "▒", 4 if y < 20 else 6, 0)

    else:  # emerald_canopy / arcade_neon
        for y in range(16, 25):
            ch = "░" if y < 19 else ("▒" if y < 22 else "▓")
            fg = 2 if y < 21 else 10
            for x in range(W):
                c.put(x, y, ch, fg, 0)
        sprinkle_stars(26, (10, 14, 11, 15), y_max=16)


# --- Layer 2: Midground Scenery & Architecture -------------------------------

def _draw_midground(c: AnsiCanvas, style: str, seed: int):
    W = 40
    if style == "volcanic_peaks":
        for x in range(W):
            peak = 16 + ((abs((x * 3 + seed) % 14 - 7)) // 2)
            for y in range(peak, 22):
                c.put(x, y, "█" if y > peak else "▄", 0 if y > peak + 1 else 4, 0)
    elif style == "city_skyline" or style == "cyber_skyline":
        lit_col = 14 if style == "city_skyline" else 13
        wall_fg = 3 if style == "city_skyline" else 9
        wall_bg = 1
        # Procedural stepped skyscrapers across cols 2..37
        x = 2
        idx = 0
        while x < 37:
            bw = 4 + ((seed + idx * 5) % 4)
            bh = 6 + ((seed + idx * 11) % 7)
            top_y = 21 - bh
            if x + bw > 38:
                bw = 38 - x
            if bw >= 3:
                # Spire on tallest towers
                if bh >= 10:
                    c.put(x + bw // 2, top_y - 1, "│", 12, 0)
                for y in range(top_y, 21):
                    for dx in range(bw):
                        is_win = (y > top_y and dx > 0 and dx < bw - 1 and (dx + y) % 2 == 0 and ((seed + x * 3 + y * 7) % 3 != 0))
                        if y == top_y:
                            c.put(x + dx, y, "▄", 11 if style == "city_skyline" else 13, 0)
                        elif is_win:
                            c.put(x + dx, y, "■", lit_col, wall_bg)
                        else:
                            c.put(x + dx, y, "█", wall_fg, wall_bg)
            x += bw + 1
            idx += 1
    elif style == "gothic_mansion":
        mansion = [
            "            ▲            ▲            ",
            "           ▄█▄    ▲     ▄█▄           ",
            "           █■█   ▄█▄    █■█           ",
            "        ▄█████▄▄█████▄▄█████▄         ",
            "        ██■█■████■█■████■█■██         ",
            "      ▄███████████████████████▄       ",
            "      ██■██■██■██▀▀▀██■██■██■██       ",
            "      ███████████   ███████████       ",
        ]
        c.stamp(1, 13, mansion, {
            "▲": ("│", 8, -1), "▄": ("▄", 8, -1), "▀": ("▀", 8, 0),
            "█": ("█", 0, 8), "■": ("■", 14, 0),
        })
    elif style == "ringed_world":
        planet = [
            "                 ▄▄▄▄▄       ",
            "              ▄████████▄ ▄▄  ",
            "          ▄▄▄████▓▒█████▄█▀  ",
            "        ▄██▀ ████▒░█████▀    ",
            "       ▀▀     ▀████████▀     ",
            "                 ▀▀▀▀▀       ",
        ]
        c.stamp(8, 10, planet, {
            "█": ("█", 5, -1), "▄": ("▄", 13, -1), "▀": ("▀", 13, -1),
            "▓": ("▓", 13, 5), "▒": ("▒", 5, 1), "░": ("░", 1, 0),
        })
        # Gold planetary ring tips
        for rx, ry in [(16, 13), (17, 13), (18, 12), (19, 12), (33, 11), (34, 11), (32, 12)]:
            c.put(rx, ry, "█", 14, 0)
    elif style == "castle_battlements":
        castle = [
            "  █ █ █        ▄███▄        █ █ █   ",
            "  █████       ███████       █████   ",
            "  █■█■█▄▄▄▄▄▄▄██■█■██▄▄▄▄▄▄▄█■█■█   ",
            "  ███████████████████████████████   ",
            "  █████▓████▓███▀▀▀███▓████▓█████   ",
        ]
        c.stamp(2, 16, castle, {
            "█": ("█", 8, 0), "▄": ("▄", 7, -1), "▀": ("▀", 6, 0),
            "▓": ("▓", 7, 8), "■": ("■", 14, 0),
        })


# --- Layer 3: High-Craft CP437 Hero Focal Artworks ---------------------------

_HERO_ART: dict[str, tuple[list[str], dict[str, tuple[str, int, int]]]] = {
    "demon_skull": (
        [
            "    ▄█▄                  ▄█▄    ",
            "   ██▀██▄   ▄▄████▄▄   ▄██▀██   ",
            "   ▀██▄▀████████████████▀▄██▀   ",
            "     ▀████████████████████▀     ",
            "      ████▀▀▀██████▀▀▀████      ",
            "      ███  ■  ████  ■  ███      ",
            "      ▀████▄▄▄████▄▄▄████▀      ",
            "        ▀█████▀██▀█████▀        ",
            "          ███▀█▀█▀█▀███         ",
            "           ▀█████████▀          ",
        ],
        {"█": ("█", 4, 0), "▄": ("▄", 12, -1), "▀": ("▀", 12, -1), "■": ("■", 14, 0)},
    ),
    "blood_hand": (
        [
            "         ▄█   ▄█▄         ",
            "    ▄█   ██   ███   ▄█    ",
            "    █▓   █▓   ██▓   ▓█    ",
            "    █▓▄  █▓▄  ██▓  ▄▓█    ",
            "     ██▓▄██▓▄███▓▄██▓     ",
            "  ▄   ████▓▓▓▓▓▓████   ▄  ",
            "  █▓▄ ███▓░    ░▓███ ▄▓█  ",
            "   ▀█████░  ░░  ░█████▀   ",
            "     ████▓▄ ░░ ▄▓████     ",
            "      ▀████▓▓▓▓████▀      ",
            "        ▀████████▀        ",
        ],
        {"█": ("█", 12, -1), "▄": ("▄", 12, -1), "▀": ("▀", 12, -1),
         "▓": ("▓", 12, 4), "░": ("░", 4, 0)},
    ),
    "pirate_skull": (
        [
            "  \\       ▄▄███████▄▄       /  ",
            "   \\\\   ▄█████████████▄   //   ",
            "    \\\\  ███▀▀ ███ ▀▀███  //    ",
            "     \\\\ ███   ███   ███ //     ",
            "      \\\\▀████▄▀█▀▄████▀//      ",
            "       XX  ▀███████▀  XX       ",
            "      //    █▀█▀█▀█    \\\\      ",
            "     //      ▀▀▀▀▀      \\\\     ",
        ],
        {"█": ("█", 15, 0), "▄": ("▄", 15, -1), "▀": ("▀", 15, -1),
         "\\": ("\\", 11, -1), "/": ("/", 11, -1), "X": ("█", 14, 0)},
    ),
    "starfighter": (
        [
            "      ▄                         ",
            "     ███▄       ───═══>         ",
            "  ▄██▓████▄▄                    ",
            " █████▓██████>  ───═══>         ",
            "  ▀██▓████▀▀                    ",
            "     ███▀                       ",
            "      ▀                         ",
        ],
        {"█": ("█", 11, -1), "▄": ("▄", 15, -1), "▀": ("▀", 3, -1),
         "▓": ("▓", 15, 11), "─": ("─", 12, -1), "═": ("═", 14, -1), ">": (">", 15, -1)},
    ),
    "cyber_visor": (
        [
            "       ▄▄████████████▄▄         ",
            "     ▄██████████████████▄       ",
            "    ████▓▓▓▓▓▓▓▓▓▓▓▓▓▓████      ",
            "   ▐███▌██████████████▐███▌     ",
            "   ▐███▌▓▓▓▓▓▓▓▓▓▓▓▓▓▓▐███▌     ",
            "    ████▄▄▄▄▄▄▄▄▄▄▄▄▄▄████      ",
            "     ▀██████▀████▀██████▀       ",
            "       ▀▀████▄██▄████▀▀         ",
        ],
        {"█": ("█", 8, 0), "▄": ("▄", 7, -1), "▀": ("▀", 7, -1),
         "▌": ("▌", 14, 0), "▐": ("▐", 14, 0), "▓": ("▓", 12, 4)},
    ),
    "dragon_sword": (
        [
            "              ▄█▄               ",
            "             ▐█▓█▌              ",
            "             ▐█▓█▌              ",
            "     ▄▄▄▄▄▄▄▄▐█▓█▌▄▄▄▄▄▄▄▄      ",
            "    ██████████▓█▓██████████     ",
            "     ▀▀▀▀▀▀██▐█▓█▌██▀▀▀▀▀▀      ",
            "           ██▐█▓█▌██            ",
            "            ▀█████▀             ",
            "              ▀█▀               ",
        ],
        {"█": ("█", 14, 0), "▄": ("▄", 15, -1), "▀": ("▀", 6, -1),
         "▌": ("▌", 7, -1), "▐": ("▐", 7, -1), "▓": ("▓", 15, 7)},
    ),
    "battle_tank": (
        [
            "            ▄▄██████▄▄          ",
            "          ▄████████████═══════  ",
            "       ▄▄████████████████▄▄     ",
            "     ▄██████████████████████▄   ",
            "    ▐█■██■██■██■██■██■██■██■█▌  ",
            "     ▀██████████████████████▀   ",
        ],
        {"█": ("█", 10, 0), "▄": ("▄", 2, -1), "▀": ("▀", 2, -1),
         "▌": ("▌", 8, -1), "▐": ("▐", 8, -1), "■": ("■", 14, 0), "═": ("═", 14, -1)},
    ),
    "turbo_car": (
        [
            "         ▄▄████████████▄▄       ",
            "      ▄████▓██████████▓████▄    ",
            "   ▄▄██████▀▀        ▀▀██████▄▄ ",
            "  █████████  ████████  █████████",
            "   ▀████▀                ▀████▀ ",
        ],
        {"█": ("█", 12, 0), "▄": ("▄", 12, -1), "▀": ("▀", 8, -1), "▓": ("▓", 11, 3)},
    ),
    "arcane_key": (
        [
            "            ▄█████▄             ",
            "          ▄██▀   ▀██▄           ",
            "          ██▌  ■  ▐██           ",
            "          ▀██▄   ▄██▀           ",
            "            ▀██▓██▀             ",
            "              █▓█               ",
            "              █▓███             ",
            "              █▓█               ",
            "              █▓████            ",
        ],
        {"█": ("█", 14, 0), "▄": ("▄", 14, -1), "▀": ("▀", 6, -1),
         "▌": ("▌", 14, -1), "▐": ("▐", 14, -1), "▓": ("▓", 15, 14), "■": ("■", 11, 0)},
    ),
    "arcade_hero": (
        [
            "      *     ▄█████▄     *       ",
            "          ▄█████████▄           ",
            "         ███▀▀███▀▀███          ",
            "        ▐███■ ███ ■███▌         ",
            "        ▐█████████████▌         ",
            "         ███▀█▀█▀█▀███          ",
            "          ▀█████████▀           ",
        ],
        {"*": ("*", 14, -1), "█": ("█", 10, 0), "▄": ("▄", 10, -1), "▀": ("▀", 2, -1),
         "▌": ("▌", 2, -1), "▐": ("▐", 2, -1), "■": ("■", 14, 0)},
    ),
    "city_bridge": (
        [
            "       ▄█▄             ▄█▄      ",
            "      █▀█▀█   ▄▄▄▄▄   █▀█▀█     ",
            "  ════█═█═█═══█████═══█═█═█════ ",
        ],
        {"█": ("█", 14, 1), "▄": ("▄", 12, -1), "▀": ("▀", 14, -1), "═": ("═", 15, 1)},
    ),
}


def _select_tdf_font(fonts: dict[str, TdfFont], preferred: list[str], word: str, max_w: int = 36, max_h: int = 10, seed: int = 0) -> tuple[TdfFont | None, int]:
    """Pick the highest-impact bundled 1990s TheDraw font that fits cleanly in max_w x max_h."""
    if not fonts:
        return None, 0
    # Rotate preferred list slightly by title hash so same-genre games get visual variety!
    ordered = list(preferred)
    if len(ordered) > 2:
        rot = seed % min(3, len(ordered))
        ordered = ordered[rot:] + ordered[:rot]
    # Add color-adaptive Block .TDF fallbacks first (they take the artwork's custom gradient!),
    # followed by compact Color .TDF fallbacks across varied palettes.
    for fb in ("Hobbes", "3D-Fade", "SmallRounded", "ThickOutline", "Raster", "Medieval", "Shadow", "FBR Silver", "FBR Cyan", "FBR Purple", "FBR Red"):
        if fb not in ordered:
            ordered.append(fb)

    for fname in ordered:
        f = fonts.get(fname)
        if not f:
            continue
        for tighten in (0, 1):
            w, h = measure_tdf_word(f, word, tighten=tighten)
            if w > 0 and w <= max_w and h <= max_h:
                return f, tighten
    return None, 0


def _split_art_title(title: str) -> tuple[str, str]:
    clean = re.sub(r"[^A-Za-z0-9 &:\-+!]", "", title).strip()
    # Strip verbose prefixes like "The Secret of " so iconic title pops in big .TDF!
    for pfx in ("the secret of ", "the legend of ", "the chronicles of "):
        if clean.lower().startswith(pfx):
            clean = clean[len(pfx):].strip()
            break
    words = clean.split()
    if not words:
        return ("DOS", "")
    if len(words) > 1 and words[0].lower() == "the":
        words = words[1:]
    if len(words) == 1:
        return (words[0][:9].upper(), "")
    # Keep line 1 short (<= 8 chars) so big chunky .TDF fonts ALWAYS fit cleanly!
    if len(words[0]) + 1 + len(words[1]) <= 7:
        l1 = f"{words[0]} {words[1]}".upper()
        l2 = " ".join(words[2:])[:28].upper()
    else:
        l1 = words[0][:9].upper()
        l2 = " ".join(words[1:])[:28].upper()
    return (l1, l2)


def _draw_right_acid_dossier(
    c: AnsiCanvas,
    *,
    title: str,
    year: str,
    genres: list[str],
    developer: str,
    publisher: str,
    notes: str,
    max_players: str,
    play_mode: str,
    series: str,
    controls: str,
    frame_fg: int,
    frame_dim: int,
    spec_bg: int,
    accent_fg: int,
):
    """Ornate 1990s ACiD-style right-hand dossier panel (cols 41..79, rows 0..24)."""
    c.rect(41, 0, 39, 25, " ", 7, 0)
    c.box(41, 0, 39, 25, fg=frame_dim, bg=0, double=False)

    # Ornate ACiD top & bottom corner accents (░▒▓█)
    c.text(41, 0, "╔═▓▒░", fg=frame_fg, bg=0)
    c.text(75, 0, "░▒▓═╗", fg=frame_fg, bg=0)
    c.text(41, 24, "╚═▓▒░", fg=frame_fg, bg=0)
    c.text(75, 24, "░▒▓═╝", fg=frame_fg, bg=0)

    # Top title banner inside dossier
    hdr = f" {title[:26].upper()} "
    hx = 41 + max(5, (39 - len(hdr)) // 2)
    c.text(hx, 0, hdr[:29], fg=accent_fg, bg=0)

    # Extract audio hardware tags from series playlists
    ser_low = (series or "").lower()
    audio_tags = []
    if "mt-32" in ser_low:
        audio_tags.append("MT-32")
    if "sound canvas" in ser_low:
        audio_tags.append("SC-55")
    if "gravis ultrasound" in ser_low:
        audio_tags.append("GUS")
    audio_tags.append("SB/AdLib")

    genre_str = ", ".join(g for g in genres if g) or "DOS"
    specs = [
        ("Year", year or "n/a"),
        ("Genre", genre_str),
        ("Dev", developer or "n/a"),
        ("Pub", publisher or "n/a"),
        ("Mode", f"{max_players or '1'}P {play_mode or 'Single'}"),
        ("Audio", ", ".join(audio_tags)),
    ]

    ctrl_lines = textwrap.wrap(controls, width=35)[:2] if controls else []
    ctrl_height = (len(ctrl_lines) + 2) if ctrl_lines else 0
    max_syn = 25 - 2 - len(specs) - ctrl_height - 1

    wrapped: list[str] = []
    for para in (notes or "").split("\n\n"):
        if not para.strip():
            continue
        if wrapped:
            wrapped.append("")
        wrapped.extend(textwrap.wrap(para, width=35, break_long_words=True, break_on_hyphens=False))
    if not wrapped:
        wrapped = ["No description available."]
    if len(wrapped) > max_syn:
        wrapped = wrapped[:max_syn]
        last = wrapped[-1]
        wrapped[-1] = (last[:32].rstrip() + "...") if len(last) > 32 else (last.rstrip() + "...")

    for i, ln in enumerate(wrapped):
        c.text(43, 1 + i, ln[:35], fg=15 if i == 0 else 7, bg=0)

    if ctrl_lines:
        cy = 24 - len(specs) - len(ctrl_lines) - 2
        c.text(42, cy, "├" + ("─" * 37) + "┤", fg=frame_dim, bg=0)
        c.text(44, cy, " CONTROLS ", fg=accent_fg, bg=0)
        for i, cl in enumerate(ctrl_lines):
            c.text(43, cy + 1 + i, cl[:35], fg=11, bg=0)

    # Iconic solid-colored DOS spec table at bottom of right dossier!
    spec_y = 24 - len(specs)
    c.rect(42, spec_y, 37, len(specs), " ", fg=15, bg=spec_bg)
    for i, (k, v) in enumerate(specs):
        c.text(43, spec_y + i, f"{k:<6}:", fg=14, bg=spec_bg)
        c.text(51, spec_y + i, v[:27], fg=15, bg=spec_bg)


def render_master_ansi(
    *,
    title: str,
    year: str | None = None,
    genres: list[str] | tuple[str, ...] | None = None,
    developer: str | None = None,
    publisher: str | None = None,
    notes: str = "",
    source: str | None = None,
    max_players: str | int | None = None,
    play_mode: str | None = None,
    series: str | None = None,
    dosname: str = "",
    controls: str = "",
    ai_cache_dir: str | None = None,
    ai_blueprint: dict[str, Any] | None = None,
    collection_root: str = "",
    catalog_title: str = "",
) -> tuple[bytes, list[str]]:
    """Render a rich 1990s TheDraw-grade 80x25 DOS ANSI artwork.

    If a cached AI-authored artwork exists in ``ai_cache_dir`` (and no explicit
    ``ai_blueprint`` override is being rendered), returns the cached artwork.
    """
    clean_title = (title or "Unknown").strip()
    slug = _game_slug(clean_title, dosname)

    # Check cached AI-enhanced artwork on disk first!
    if ai_blueprint is None:
        cdir = ai_cache_dir or default_ai_cache_dir()
        cached_path = os.path.join(cdir, f"{slug}.ans")
        if os.path.isfile(cached_path):
            try:
                return open(cached_path, "rb").read(), []
            except OSError:
                pass

    g_list = [str(g).strip() for g in (genres or []) if str(g).strip()]
    seed = _det_hash(clean_title + (year or ""))
    theme_key = _classify_theme(clean_title, notes, g_list, series or "")
    if ai_blueprint and ai_blueprint.get("theme") in _THEMES:
        theme_key = ai_blueprint["theme"]
    th = _THEMES[theme_key]

    c = AnsiCanvas(80, 25)

    # Layer 1: Full-bleed atmospheric backdrop
    sky = (ai_blueprint or {}).get("sky") or th["sky"]
    _draw_atmosphere(c, sky, seed)

    # Layer 2: Midground scenery/architecture
    mid = (ai_blueprint or {}).get("midground") or th["midground"]
    if mid != "none":
        _draw_midground(c, mid, seed)

    # Layer 3 + Layer 4: Measure Authentic 1990s TheDraw (.TDF) Title first so Hero art sits cleanly below it!
    tdf_fonts = load_tdf_fonts()
    w1, w2 = _split_art_title(clean_title)
    if ai_blueprint and ai_blueprint.get("title_line1"):
        w1 = str(ai_blueprint["title_line1"])[:12].upper()
        w2 = str(ai_blueprint.get("title_line2", ""))[:16].upper()

    logo_dna = (
        analyze_box_art_logo_dna(collection_root=collection_root, title=clean_title, catalog_title=catalog_title)
        if collection_root
        else None
    )
    font1, tight1 = (None, 0)
    if ai_blueprint and ai_blueprint.get("tdf_font") in tdf_fonts:
        font1, tight1 = _select_tdf_font(tdf_fonts, [ai_blueprint["tdf_font"]] + list(th["fonts"]), w1, max_w=38, max_h=9, seed=seed)
    elif logo_dna:
        logo_plan = _pick_maximized_tdf_layout(
            tdf_fonts,
            w1,
            logo_dna["primary"],
            max_w=38,
            max_h=8,
            prefer_single_line=True,
            logo_dna=logo_dna,
            seed=seed,
        )
        if logo_plan:
            font1, _, tight1 = logo_plan[0]
    if font1 is None:
        font1, tight1 = _select_tdf_font(tdf_fonts, list(th["fonts"]), w1, max_w=38, max_h=9, seed=seed)
    if font1:
        tw1, th1 = measure_tdf_word(font1, w1, tighten=tight1)
        y_after = 1 + th1
    else:
        tw1, th1 = len(w1), 2
        y_after = 4

    font2, tight2 = (None, 0)
    use_ribbon_w2 = False
    if w2:
        # Leave generous vertical room for the hero centerpiece (>= 10 rows below title)
        font2, tight2 = _select_tdf_font(
            tdf_fonts,
            ["FBR Cyan", "FBR Red", "FBR Silver", "FBR Purple", "FBR Green", "NemesisWHQ", "Cardinals Bl", "Hobbes"],
            w2,
            max_w=36,
            max_h=4,
            seed=seed + 3,
        )
        if font2 and y_after + 4 <= 11:
            y_after_all = y_after + 4
        else:
            font2 = None
            use_ribbon_w2 = True
            y_after_all = min(y_after, 10) + 1
    else:
        y_after_all = y_after

    # Layer 3: Hero foreground centerpiece (custom AI CP437 art OR rich scene hero!)
    hero_drawn = False
    if ai_blueprint and isinstance(ai_blueprint.get("hero_rows"), list) and isinstance(ai_blueprint.get("hero_palette"), dict):
        max_hero_rows = max(7, min(12, 22 - y_after_all))
        h_rows = [str(r)[:38] for r in ai_blueprint["hero_rows"][:max_hero_rows]]
        raw_pal = ai_blueprint["hero_palette"]
        pmap: dict[str, tuple[str, int, int]] = {}
        for sym, spec in raw_pal.items():
            if not sym or not isinstance(spec, (list, tuple)) or len(spec) < 2:
                continue
            ch_s = str(spec[0])[:1] or "█"
            fg_i = int(spec[1]) & 0x0F
            bg_i = int(spec[2]) if len(spec) >= 3 else -1
            pmap[str(sym)[0]] = (ch_s, fg_i, bg_i)
        if h_rows and pmap:
            hw = max(len(r) for r in h_rows)
            hx = max(1, (40 - hw) // 2)
            # Anchor hero cleanly inside [y_after_all, 22 - len(h_rows)] so title & hero never collide
            hy_min = min(y_after_all, max(8, 22 - len(h_rows)))
            hy_max = max(hy_min, 22 - len(h_rows))
            req_y = int(ai_blueprint.get("hero_y", hy_max))
            hy = max(hy_min, min(hy_max, req_y))
            c.stamp(hx, hy, h_rows, pmap, transparent_bg=True)
            hero_drawn = True

    if not hero_drawn:
        hero_key = (ai_blueprint or {}).get("hero") or th["hero"]
        if hero_key in _HERO_ART:
            h_rows, h_map = _HERO_ART[hero_key]
            hw = max(len(r) for r in h_rows)
            hx = max(1, (40 - hw) // 2)
            hy = max(y_after_all, 22 - len(h_rows))
            c.stamp(hx, hy, h_rows, h_map, transparent_bg=True)

    # Layer 4: Draw the TheDraw (.TDF) Title over sky/midground cleanly
    if font1:
        ox1 = max(1, (40 - tw1) // 2)
        c.draw_tdf_word(font1, ox1, 1, w1, tighten=tight1, block_gradient=th["gradient"], add_shadow=True, clip_x1=40)
    else:
        ox1 = max(1, (40 - len(w1)) // 2)
        c.text(ox1, 2, w1, fg=15, bg=0)

    if w2:
        if font2:
            tw2, _ = measure_tdf_word(font2, w2, tighten=tight2)
            ox2 = max(1, (40 - tw2) // 2)
            c.draw_tdf_word(font2, ox2, y_after, w2, tighten=tight2, block_gradient=th["gradient"], add_shadow=True, clip_x1=40)
        elif use_ribbon_w2:
            rib = f"═ {w2[:32]} ═"
            c.text(max(1, (40 - len(rib)) // 2), min(y_after, 10), rib, fg=th["accent_fg"], bg=0, keep_bg=True)

    # Bottom artist banner / tagline + crisp 90s footer strip on left panel
    tagline = (ai_blueprint or {}).get("tagline") or clean_title[:36]
    tagline = str(tagline).strip()[:36]
    c.rect(0, 22, 40, 2, " ", 7, 0)
    c.text(0, 22, "░▒▓" + ("═" * 34) + "▓▒░", fg=th["frame_dim"], bg=0)
    c.text(max(1, (40 - len(tagline)) // 2), 23, tagline, fg=th["accent_fg"], bg=0)
    yr_s = (year or "").strip()
    dev_s = (developer or "").strip()[:28]
    sig = f"{yr_s} {dev_s}".strip()[:38]
    c.rect(0, 24, 40, 1, " ", 7, 0)
    c.text(max(1, (40 - len(sig)) // 2), 24, sig, fg=7, bg=0)

    # Layer 5: Ornate ACiD right-hand dossier panel
    ai_ctrls = str((ai_blueprint or {}).get("controls") or controls or "").strip()
    _draw_right_acid_dossier(
        c,
        title=clean_title,
        year=yr_s,
        genres=g_list,
        developer=developer or "",
        publisher=publisher or "",
        notes=notes,
        max_players=str(max_players) if max_players not in (None, "") else "1",
        play_mode=play_mode or "Single Player",
        series=series or "",
        controls=ai_ctrls,
        frame_fg=th["frame_fg"],
        frame_dim=th["frame_dim"],
        spec_bg=th["spec_bg"],
        accent_fg=th["accent_fg"],
    )

    return c.encode_msdos_ansi(), []


# =============================================================================
# 4. eXoDOS Box Art Lookup + DOS-Safe CP437 Perceptual Master Solver (█▓▒░▀▄)
# =============================================================================

_VGA16_RGB: tuple[tuple[int, int, int], ...] = (
    (0, 0, 0),        # 0 Black
    (0, 0, 170),      # 1 Blue
    (0, 170, 0),      # 2 Green
    (0, 170, 170),    # 3 Cyan
    (170, 0, 0),      # 4 Red
    (170, 0, 170),    # 5 Magenta
    (170, 85, 0),     # 6 Brown / Amber
    (170, 170, 170),  # 7 Light Gray
    (85, 85, 85),     # 8 Dark Gray
    (85, 85, 255),    # 9 Bright Blue
    (85, 255, 85),    # 10 Bright Green
    (85, 255, 255),   # 11 Bright Cyan
    (255, 85, 85),    # 12 Bright Red
    (255, 85, 255),   # 13 Bright Magenta
    (255, 255, 85),   # 14 Yellow
    (255, 255, 255),  # 15 White
)

_CP437_MASTER_CANDIDATES: list[tuple[str, int, int, tuple[int, int, int], tuple[int, int, int], float]] = []


def _vga_dist2(c1: tuple[int, int, int], c2: tuple[int, int, int]) -> float:
    rm = (c1[0] + c2[0]) * 0.5
    dr = c1[0] - c2[0]
    dg = c1[1] - c2[1]
    db = c1[2] - c2[2]
    return (2.0 + rm / 256.0) * dr * dr + 4.0 * dg * dg + (2.0 + (255.0 - rm) / 256.0) * db * db


def _build_cp437_master_candidates() -> list[tuple[str, int, int, tuple[int, int, int], tuple[int, int, int], float]]:
    if _CP437_MASTER_CANDIDATES:
        return _CP437_MASTER_CANDIDATES
    # 1) Half-blocks ▀ (fg top, bg bottom) & ▄ (bg top, fg bottom) — strictly DOS-safe 16 fg x 8 bg (zero blink!)
    for fg in range(16):
        fc = _VGA16_RGB[fg]
        for bg in range(8):
            bc = _VGA16_RGB[bg]
            if fg == bg:
                _CP437_MASTER_CANDIDATES.append((" ", fg, bg, bc, bc, 0.0))
                continue
            _CP437_MASTER_CANDIDATES.append(("▀", fg, bg, fc, bc, 0.0))
            _CP437_MASTER_CANDIDATES.append(("▄", fg, bg, bc, fc, 0.0))
    # 2) Solid bright block █ (fg 8..15, bg 0)
    for fg in range(8, 16):
        fc = _VGA16_RGB[fg]
        _CP437_MASTER_CANDIDATES.append(("█", fg, 0, fc, fc, 0.0))
    # 3) Authentic CP437 shading blocks ░ (25%), ▒ (50%), ▓ (75%) — matches our master solver
    for glyph, alpha in (("░", 0.25), ("▒", 0.50), ("▓", 0.75)):
        for fg in range(16):
            fc = _VGA16_RGB[fg]
            for bg in range(8):
                if fg == bg:
                    continue
                bc = _VGA16_RGB[bg]
                # Only allow sensible color pairs (avoid ugly clashing complementary dither)
                if _vga_dist2(fc, bc) > 220000:
                    continue
                mix = (
                    int(fc[0] * alpha + bc[0] * (1.0 - alpha)),
                    int(fc[1] * alpha + bc[1] * (1.0 - alpha)),
                    int(fc[2] * alpha + bc[2] * (1.0 - alpha)),
                )
                # Tiny penalty so crisp half-blocks win on sharp edges, shades win on smooth midtones
                _CP437_MASTER_CANDIDATES.append((glyph, fg, bg, mix, mix, 350.0))
    return _CP437_MASTER_CANDIDATES


def _launchbox_sanitize(name: str) -> str:
    return re.sub(r"[:'/\\*?\"<>|]", "_", name).strip()


import threading

_DIR_INDEX_LOCK = threading.Lock()
_DIR_FILE_INDEX: dict[str, dict[str, str]] = {}


def clear_dir_index_cache() -> None:
    """Clear the cached eXoDOS artwork directory index (mainly for tests)."""
    with _DIR_INDEX_LOCK:
        _DIR_FILE_INDEX.clear()


def _get_dir_file_index(directory: str) -> dict[str, str]:
    """Return a cached {lowercase_filename: full_path} map for ``directory`` via a single scandir."""
    with _DIR_INDEX_LOCK:
        cached = _DIR_FILE_INDEX.get(directory)
        if cached is not None:
            return cached
    entries: dict[str, str] = {}
    try:
        with os.scandir(directory) as it:
            for entry in it:
                try:
                    if entry.is_file():
                        entries[entry.name.lower()] = entry.path
                except OSError:
                    continue
    except OSError:
        entries = {}
    with _DIR_INDEX_LOCK:
        _DIR_FILE_INDEX[directory] = entries
    return entries


def _resolve_images_roots(collection_root: str) -> list[str]:
    """Return candidate LaunchBox Images/<Platform> roots (MS-DOS and/or Windows 3x)."""
    if not collection_root or not os.path.isdir(collection_root):
        return []
    images_base = os.path.join(collection_root, "Images")
    if not os.path.isdir(images_base):
        return []
    is_win3x_col = (
        os.path.isdir(os.path.join(collection_root, "eXo", "eXoWin3x"))
        or os.path.isdir(os.path.join(collection_root, "eXo", "eXoWin3X"))
        or os.path.isfile(os.path.join(collection_root, "Data", "Platforms", "Windows 3x.xml"))
    )
    order = (
        ("Windows 3x", "MS-DOS") if is_win3x_col else ("MS-DOS", "Windows 3x")
    )
    return [
        os.path.join(images_base, plat)
        for plat in order
        if os.path.isdir(os.path.join(images_base, plat))
    ]


def find_exodos_box_art(collection_root: str, title: str, catalog_title: str = "") -> str | None:
    """Fast indexed lookup of eXoDOS / eXoWin3x Box - Front (or Title Screenshot) artwork."""
    img_roots = _resolve_images_roots(collection_root)
    if not img_roots:
        return None

    raw_names: list[str] = []
    for raw in (title, catalog_title):
        s = (raw or "").strip()
        if not s:
            continue
        stripped = re.sub(r"\s*\(\d{4}\)\s*$", "", s).strip()
        for v in (stripped, s):
            if v and v not in raw_names:
                raw_names.append(v)
        if ", The" in stripped:
            reord = "The " + stripped.replace(", The", "").strip()
            if reord not in raw_names:
                raw_names.append(reord)

    sanitized: list[str] = []
    for rn in raw_names:
        sn = _launchbox_sanitize(rn).lower()
        if sn and sn not in sanitized:
            sanitized.append(sn)
        # Also try replacing '&' or collapsing multiple underscores
        sn2 = re.sub(r"_+", "_", sn)
        if sn2 and sn2 not in sanitized:
            sanitized.append(sn2)

    search_dirs: list[str] = []
    for img_root in img_roots:
        box_front = os.path.join(img_root, "Box - Front")
        box_3d = os.path.join(img_root, "Box - 3D")
        search_dirs.extend([
            box_front,
            os.path.join(box_front, "North America"),
            os.path.join(box_front, "United States"),
            os.path.join(box_front, "World"),
            os.path.join(box_front, "Europe"),
            os.path.join(box_front, "United Kingdom"),
            box_3d,
            os.path.join(box_3d, "North America"),
            os.path.join(box_3d, "World"),
            os.path.join(img_root, "Advertisement Flyer - Front"),
            os.path.join(img_root, "Screenshot - Game Title"),
            os.path.join(img_root, "Screenshot - Gameplay"),
            os.path.join(img_root, "Fanart - Box - Front"),
        ])
    suffixes = ("-01.jpg", "-01.png", "-02.jpg", "-00.png", "-00.jpg", "-01.jpeg", ".jpg", ".png")

    for d in search_dirs:
        idx = _get_dir_file_index(d)
        if not idx:
            continue
        for base in sanitized:
            for suf in suffixes:
                hit = idx.get(base + suf)
                if hit is not None:
                    return hit
    return None


def find_exodos_clear_logo(collection_root: str, title: str, catalog_title: str = "") -> str | None:
    """Locate the isolated transparent eXoDOS / eXoWin3x Clear Logo PNG for a game."""
    img_roots = _resolve_images_roots(collection_root)
    cl_roots = [
        os.path.join(r, "Clear Logo")
        for r in img_roots
        if os.path.isdir(os.path.join(r, "Clear Logo"))
    ]
    if not cl_roots:
        return None
    cl_root = cl_roots[0]

    raw_names: list[str] = []
    for raw in (title, catalog_title):
        s = (raw or "").strip()
        if not s:
            continue
        stripped = re.sub(r"\s*\(\d{4}\)\s*$", "", s).strip()
        for v in (stripped, s):
            if v and v not in raw_names:
                raw_names.append(v)
        if ", The" in stripped:
            reord = "The " + stripped.replace(", The", "").strip()
            if reord not in raw_names:
                raw_names.append(reord)

    sanitized: list[str] = []
    for rn in raw_names:
        sn = _launchbox_sanitize(rn).lower()
        if sn and sn not in sanitized:
            sanitized.append(sn)
        sn2 = re.sub(r"_+", "_", sn)
        if sn2 and sn2 not in sanitized:
            sanitized.append(sn2)

    search_dirs = [
        cl_root,
        os.path.join(cl_root, "North America"),
        os.path.join(cl_root, "United States"),
        os.path.join(cl_root, "World"),
        os.path.join(cl_root, "Europe"),
        os.path.join(cl_root, "United Kingdom"),
    ]
    suffixes = ("-01.png", "-02.png", "-00.png", "-01.jpg", ".png", ".jpg")
    for d in search_dirs:
        idx = _get_dir_file_index(d)
        if not idx:
            continue
        for base in sanitized:
            for suf in suffixes:
                hit = idx.get(base + suf)
                if hit is not None:
                    return hit
    return None


def _rgb_to_logo_vga_family(r: int, g: int, b: int) -> str | None:
    """Map an RGB pixel from a box-art logo to its IBM VGA color family (None for black outlines)."""
    mx = max(r, g, b)
    mn = min(r, g, b)
    if mx < 38:
        return None
    sat = (mx - mn) / float(mx) if mx > 0 else 0.0
    if sat < 0.22:
        return "silver"
    d = float(mx - mn)
    if mx == r:
        h = (60.0 * ((g - b) / d)) % 360.0
    elif mx == g:
        h = 60.0 * ((b - r) / d) + 120.0
    else:
        h = 60.0 * ((r - g) / d) + 240.0
    if h < 18 or h >= 338:
        return "red"
    if h < 66:
        return "red" if (h < 24 and mx < 200) else "gold"
    if h < 160:
        return "green"
    if h < 205:
        return "cyan"
    if h < 262:
        return "blue"
    return "purple"


def analyze_box_art_logo_dna(
    collection_root: str = "",
    title: str = "",
    catalog_title: str = "",
    box_art_path: str | None = None,
) -> dict[str, Any] | None:
    """Inspect the game's actual eXoDOS Clear Logo (or Box-Front title band) to extract natural typography & color DNA."""
    cl_path = find_exodos_clear_logo(collection_root, title, catalog_title) if collection_root else None
    img_path = cl_path or box_art_path or (find_exodos_box_art(collection_root, title, catalog_title) if collection_root else None)
    if not img_path or not os.path.isfile(img_path):
        return None
    is_clear = bool(cl_path and img_path == cl_path)

    try:
        from PIL import Image
        im = Image.open(img_path).convert("RGBA")
        if not is_clear:
            # Inspect the upper 38% title band of the box cover
            im = im.crop((0, 0, im.width, max(1, int(im.height * 0.38))))
        im.thumbnail((160, 120), Image.Resampling.BILINEAR)
        w, h = im.size
        px = im.load()
    except Exception:
        return None

    mask = [[False] * w for _ in range(h)]
    if is_clear:
        for y in range(h):
            for x in range(w):
                if px[x, y][3] >= 90:
                    mask[y][x] = True
    else:
        border = (
            [px[x, 0][:3] for x in range(w)]
            + [px[0, y][:3] for y in range(h)]
            + [px[w - 1, y][:3] for y in range(h)]
        )
        n_b = max(1, len(border))
        br = sum(c[0] for c in border) / n_b
        bg = sum(c[1] for c in border) / n_b
        bb = sum(c[2] for c in border) / n_b
        for y in range(h):
            for x in range(w):
                r, g, b, _ = px[x, y]
                if abs(r - br) + abs(g - bg) + abs(b - bb) > 95 and max(r, g, b) > 55:
                    mask[y][x] = True

    xs = [x for y in range(h) for x in range(w) if mask[y][x]]
    ys = [y for y in range(h) for x in range(w) if mask[y][x]]
    if not xs:
        return None

    x0, x1, y0, y1 = min(xs), max(xs), min(ys), max(ys)
    bw, bh = max(1, x1 - x0 + 1), max(1, y1 - y0 + 1)

    counts = {k: 0 for k in ("red", "gold", "green", "cyan", "blue", "purple", "silver")}
    bright_hues = {k: 0 for k in ("red", "gold", "green", "cyan", "blue", "purple")}
    fg_pixels = 0
    edge_pixels = 0
    dark_red_px = 0

    for y in range(y0, y1 + 1):
        for x in range(x0, x1 + 1):
            if not mask[y][x]:
                continue
            fg_pixels += 1
            if (
                x == x0 or x == x1 or y == y0 or y == y1
                or not mask[y - 1][x] or not mask[y + 1][x]
                or not mask[y][x - 1] or not mask[y][x + 1]
            ):
                edge_pixels += 1
            r, g, b, _ = px[x, y]
            fam = _rgb_to_logo_vga_family(r, g, b)
            if fam:
                counts[fam] += 1
                if fam != "silver" and max(r, g, b) >= 165:
                    bright_hues[fam] += 1
                if fam == "red" and r > 70 and g < 65 and b < 65:
                    dark_red_px += 1

    total_colored = sum(counts.values()) or 1
    vibrant = {k: v for k, v in counts.items() if k != "silver"}
    vib_total = sum(vibrant.values())
    if vib_total >= total_colored * 0.22:
        vib_ord = sorted(vibrant.items(), key=lambda kv: kv[1], reverse=True)
        primary = vib_ord[0][0]
        sec_cand = vib_ord[1] if len(vib_ord) > 1 else ("silver", 0)
        secondary = (
            sec_cand[0]
            if sec_cand[1] >= total_colored * 0.12
            else ("silver" if counts["silver"] >= total_colored * 0.20 else None)
        )
    else:
        primary = "silver"
        ordered = sorted(counts.items(), key=lambda kv: kv[1], reverse=True)
        secondary = ordered[1][0] if len(ordered) > 1 and ordered[1][1] >= total_colored * 0.12 else None

    distinct_bright = sum(1 for k, v in bright_hues.items() if v >= total_colored * 0.10)
    fill_ratio = fg_pixels / float(bw * bh)
    norm_rough = (edge_pixels / float(max(1, fg_pixels))) * min(1.0, bh / 26.0)
    aspect = bw / float(bh)
    dark_red_ratio = dark_red_px / float(total_colored)

    if dark_red_ratio >= 0.16 or (primary == "red" and dark_red_ratio >= 0.10):
        style = "blood_gritty"
    elif distinct_bright >= 3 and dark_red_ratio < 0.08:
        style = "playful_bicolor"
    elif primary == "silver" and aspect >= 5.0:
        style = "sleek_scifi"
    elif primary == "silver" and fill_ratio < 0.22 and norm_rough >= 0.35:
        style = "medieval_serif"
    elif primary in ("cyan", "blue") and aspect >= 2.5:
        style = "sleek_scifi"
    elif fill_ratio >= 0.60:
        style = "heavy_chiseled"
    elif primary == "gold" and fill_ratio < 0.50:
        style = "medieval_serif"
    else:
        style = "bold_retro"

    return {
        "primary": primary,
        "secondary": secondary,
        "style": style,
        "source": "clear_logo" if is_clear else "box_front",
        "path": img_path,
        "dark_red": round(dark_red_ratio, 3),
        "fill": round(fill_ratio, 3),
        "aspect": round(aspect, 2),
    }


def _encode_image_for_gemini(img_path: str, max_dim: int = 768) -> tuple[str, str] | None:
    """Resize/convert a box art image to a compact JPEG base64 tuple for Gemini inlineData."""
    try:
        from PIL import Image
        im = Image.open(img_path).convert("RGB")
        im.thumbnail((max_dim, max_dim), Image.Resampling.LANCZOS)
        buf = io.BytesIO()
        im.save(buf, format="JPEG", quality=85)
        return ("image/jpeg", base64.b64encode(buf.getvalue()).decode("ascii"))
    except Exception:
        try:
            raw = open(img_path, "rb").read()
            if len(raw) > 4_000_000:
                return None
            mime = "image/png" if img_path.lower().endswith(".png") else "image/jpeg"
            return (mime, base64.b64encode(raw).decode("ascii"))
        except Exception:
            return None


def paint_image_bytes_to_canvas(
    c: AnsiCanvas,
    image_bytes: bytes,
    x0: int,
    y0: int,
    w: int,
    h: int,
) -> None:
    """Master an RGB illustration into DOS-safe 16-fg x 8-bg CP437 ANSI (█ ▓ ▒ ░ ▀ ▄)."""
    from PIL import Image, ImageEnhance

    candidates = _build_cp437_master_candidates()
    im = Image.open(io.BytesIO(image_bytes)).convert("RGB")
    im = ImageEnhance.Color(im).enhance(1.22)
    im = ImageEnhance.Contrast(im).enhance(1.12)

    tw, th = w, h * 2
    src_ratio = im.width / max(1, im.height)
    dst_ratio = tw / max(1, th)
    if src_ratio > dst_ratio:
        new_w = int(im.height * dst_ratio)
        left = (im.width - new_w) // 2
        im = im.crop((left, 0, left + new_w, im.height))
    else:
        # Check if the portrait image has dark/vignette left & right borders (e.g., isolated emblem/sigil like Quake).
        # For dark-bordered portraits on wide 80x24 canvases, pad left/right with pitch black instead of
        # center-cropping away 55% of the emblem's top & bottom!
        probe_px = im.load()
        step_y = max(1, im.height // 48)
        border_total = 0
        border_dark = 0
        for py in range(0, im.height, step_y):
            for px_x in (0, 1, im.width - 2, im.width - 1):
                r, g, b = probe_px[px_x, py]
                border_total += 1
                if r < 42 and g < 42 and b < 42:
                    border_dark += 1
        dark_border_ratio = border_dark / float(max(1, border_total))

        if src_ratio < dst_ratio * 0.85 and dark_border_ratio >= 0.80:
            # Preserve the full emblem height cleanly (at most 6% bottom trim), seamlessly padded on black!
            canvas_w = int(round(im.height * dst_ratio))
            if canvas_w > im.width:
                padded = Image.new("RGB", (canvas_w, im.height), (0, 0, 0))
                padded.paste(im, ((canvas_w - im.width) // 2, 0))
                im = padded
        else:
            new_h = int(im.width / dst_ratio)
            top = (im.height - new_h) // 2
            im = im.crop((0, top, im.width, top + new_h))

    small = im.resize((tw, th), Image.Resampling.LANCZOS)
    px = small.load()

    def _clean_near_black(rgb: tuple[int, int, int]) -> tuple[int, int, int]:
        # Remove muddy charcoal JPEG noise (< 22 on all channels) while preserving midnight blue & deep crimson
        if rgb[0] < 22 and rgb[1] < 22 and rgb[2] < 22:
            return (0, 0, 0)
        return rgb

    for cy in range(h):
        for cx in range(w):
            top_rgb = _clean_near_black(px[cx, cy * 2])
            bot_rgb = _clean_near_black(px[cx, cy * 2 + 1])
            best_score = 1e18
            best = (" ", 7, 0)
            for glyph, fg, bg, ct, cb, pen in candidates:
                s = _vga_dist2(top_rgb, ct) + _vga_dist2(bot_rgb, cb) + pen
                if s < best_score:
                    best_score = s
                    best = (glyph, fg, bg)
            c.put(x0 + cx, y0 + cy, best[0], best[1], best[2])


_TDF_PALETTE_FAMILIES: dict[str, dict[str, Any]] = {
    "purple": {
        "fonts": ["Pinnacle Pur", "Amazon Purpl", "BrainDmgPpl", "ColorRounded", "Hobbes", "3D-Fade", "ThickOutline", "FBR Purple"],
        "sub_fonts": ["FBR Purple", "FBR Cyan", "FBR Silver"],
        "gradient": [(15, 0), (13, 5), (13, 5), (5, 1), (1, 0)],
        "spec_bg": 1,
        "accent_fg": 14,
    },
    "cyan": {
        "fonts": ["Amazon Cyan", "BrainDmgCyn", "Cardinals Bl", "Mechanical", "3D-Fade", "Raster", "SmallRounded", "Hobbes", "FBR Cyan"],
        "sub_fonts": ["FBR Cyan", "FBR Silver", "FBR Purple"],
        "gradient": [(15, 0), (11, 3), (11, 3), (3, 1), (9, 0)],
        "spec_bg": 1,
        "accent_fg": 11,
    },
    "blue": {
        "fonts": ["Cardinals Bl", "Mechanical", "BrainDmgBlu", "Amazon Cyan", "3D-Fade", "ThickOutline", "SmallRounded", "Hobbes", "FBR Cyan"],
        "sub_fonts": ["FBR Cyan", "FBR Silver"],
        "gradient": [(15, 0), (11, 0), (9, 1), (9, 1), (1, 0)],
        "spec_bg": 1,
        "accent_fg": 14,
    },
    "red": {
        "fonts": ["Amazon Red", "BrainDmgRed", "NemesisWHQ", "3D-Fade", "Shadow", "Hobbes", "ThickOutline", "FBR Red"],
        "sub_fonts": ["FBR Red", "FBR Silver"],
        "gradient": [(14, 0), (12, 4), (12, 4), (4, 0), (8, 0)],
        "spec_bg": 4,
        "accent_fg": 14,
    },
    "green": {
        "fonts": ["Amazon Green", "BrainDmgGrn", "Medieval", "3D-Fade", "Hobbes", "Raster", "FBR Green"],
        "sub_fonts": ["FBR Green", "FBR Cyan", "FBR Silver"],
        "gradient": [(15, 0), (10, 2), (10, 2), (2, 0), (6, 0)],
        "spec_bg": 2,
        "accent_fg": 14,
    },
    "gold": {
        "fonts": ["Medieval", "BrainDmgOrg", "BrainDmgBrn", "3D-Fade", "ThickOutline", "Hobbes", "SmallRounded", "FBR Silver"],
        "sub_fonts": ["FBR Silver", "FBR Red"],
        "gradient": [(15, 0), (14, 6), (14, 6), (6, 0), (4, 0)],
        "spec_bg": 1,
        "accent_fg": 14,
    },
    "silver": {
        "fonts": ["Belfast Silv", "DCP_1", "Vengeance Si", "Medieval", "Hobbes", "Shadow", "SmallRounded"],
        "sub_fonts": ["SmallRounded", "Hobbes"],
        "gradient": [(15, 0), (15, 0), (15, 7), (7, 0), (7, 8)],
        "spec_bg": 1,
        "accent_fg": 15,
    },
}


_TDF_FONT_FAMILY_CACHE: dict[str, str] = {}


def _classify_tdf_font_color(font: TdfFont) -> str:
    """Inspect a real .TDF font's embedded VGA glyph attributes to classify its true color family."""
    cached = _TDF_FONT_FAMILY_CACHE.get(font.name)
    if cached is not None:
        return cached
    if font.font_type == 1:
        _TDF_FONT_FAMILY_CACHE[font.name] = "adaptive"
        return "adaptive"

    color_to_family = {
        4: "red", 12: "red",
        2: "green", 10: "green",
        1: "blue", 9: "blue",
        3: "cyan", 11: "cyan",
        5: "purple", 13: "purple",
        6: "gold", 14: "gold",
        7: "silver", 15: "silver",
    }
    counts: dict[str, int] = {k: 0 for k in ("red", "green", "blue", "cyan", "purple", "gold", "silver")}
    for g in font.glyphs.values():
        for row in g.rows:
            for ch, attr in row:
                if ch == " ":
                    continue
                fg = attr & 0x0F
                fam = color_to_family.get(fg)
                if fam:
                    counts[fam] += 2 if fg >= 8 else 1

    vibrant = {k: v for k, v in counts.items() if k != "silver"}
    best_v = max(vibrant.values()) if vibrant else 0
    if best_v == 0 or counts["silver"] > best_v * 2:
        fam_out = "silver"
    else:
        fam_out = max(vibrant, key=lambda k: vibrant[k])
    _TDF_FONT_FAMILY_CACHE[font.name] = fam_out
    return fam_out


def _font_supports_text(font: TdfFont, text: str) -> bool:
    for ch in text:
        if ch == " ":
            continue
        if not (font.glyphs.get(ord(ch)) or font.glyphs.get(ord(ch.upper())) or font.glyphs.get(ord(ch.lower()))):
            return False
    return True


def _split_title_balanced_lines(title_text: str) -> list[tuple[str, ...]]:
    clean = re.sub(r"[^A-Za-z0-9 &:\-+!]", "", title_text).strip().upper()
    words = clean.split()
    if not words:
        return [("DOS",)]
    layouts: list[tuple[str, ...]] = [(" ".join(words),)]
    if len(words) >= 2:
        for cut in range(1, len(words)):
            l1 = " ".join(words[:cut])
            l2 = " ".join(words[cut:])
            if l1 and l2:
                layouts.append((l1, l2))
    return layouts


# Visual typography style taxonomy across all 33 families in our 66 bundled .TDF fonts.
# Styles: blood_gritty, heavy_chiseled, sleek_scifi, medieval_serif, bold_retro, playful_bicolor
_TDF_FONT_STYLE_PROFILES: dict[str, tuple[str, ...]] = {
    "belfast": ("blood_gritty", "heavy_chiseled", "medieval_serif"),
    "braindmg": ("blood_gritty", "bold_retro", "heavy_chiseled"),
    "cyberforce": ("blood_gritty", "sleek_scifi"),
    "death": ("blood_gritty", "medieval_serif"),
    "bodily": ("blood_gritty", "medieval_serif"),
    "nemesiswhq": ("blood_gritty", "heavy_chiseled"),
    "vengeance": ("heavy_chiseled", "blood_gritty", "sleek_scifi"),
    "mechanical": ("heavy_chiseled", "sleek_scifi"),
    "darkcs3d": ("heavy_chiseled", "sleek_scifi"),
    "dcp_1": ("heavy_chiseled", "sleek_scifi"),
    "block": ("heavy_chiseled", "sleek_scifi"),
    "defleppard": ("heavy_chiseled", "blood_gritty"),
    "deathstar": ("sleek_scifi", "heavy_chiseled"),
    "mirrow": ("sleek_scifi",),
    "utopian": ("sleek_scifi", "bold_retro"),
    "pinnacle": ("sleek_scifi", "bold_retro"),
    "3d-fade": ("sleek_scifi", "heavy_chiseled", "bold_retro"),
    "medieval": ("medieval_serif", "bold_retro"),
    "fraktur": ("medieval_serif", "blood_gritty"),
    "broadway": ("medieval_serif", "bold_retro"),
    "font 57": ("bold_retro", "heavy_chiseled"),
    "blocktronics": ("bold_retro", "heavy_chiseled", "playful_bicolor"),
    "hobbes": ("bold_retro", "heavy_chiseled", "blood_gritty"),
    "cardinals": ("bold_retro", "sleek_scifi"),
    "smallrounded": ("bold_retro", "playful_bicolor"),
    "thickoutline": ("bold_retro", "heavy_chiseled"),
    "shadow": ("bold_retro", "heavy_chiseled", "sleek_scifi"),
    "valley": ("playful_bicolor", "bold_retro"),
    "colorrounded": ("playful_bicolor",),
    "eternity": ("playful_bicolor",),
    "amazon": ("medieval_serif", "bold_retro"),
    "raster": ("sleek_scifi",),
    "fbr": ("sleek_scifi", "bold_retro"),
}


def _get_tdf_font_styles(font_name: str) -> tuple[str, ...]:
    low = (font_name or "").strip().lower()
    if low == "blocktronics":
        return _TDF_FONT_STYLE_PROFILES["blocktronics"]
    for prefix, styles in _TDF_FONT_STYLE_PROFILES.items():
        if low.startswith(prefix):
            return styles
    return ("bold_retro",)


def _pick_maximized_tdf_layout(
    tdf_fonts: dict[str, TdfFont],
    title_text: str,
    target_family: str,
    *,
    max_w: int,
    max_h: int,
    prefer_single_line: bool = False,
    logo_dna: dict[str, Any] | None = None,
    seed: int = 0,
) -> list[tuple[TdfFont, str, int]]:
    """Score all 66 bundled .TDF fonts naturally from the box-art logo's color + typography style + canvas fit."""
    if not tdf_fonts:
        return []

    primary_color = (logo_dna or {}).get("primary") or target_family
    secondary_color = (logo_dna or {}).get("secondary")
    target_style = (logo_dna or {}).get("style")

    # Compatible companion palettes when no exact color match fits
    companion_families: dict[str, set[str]] = {
        "purple": {"cyan", "blue", "silver"},
        "cyan": {"blue", "silver", "purple"},
        "blue": {"cyan", "silver", "purple"},
        "red": {"gold", "silver"},
        "green": {"cyan", "gold", "silver"},
        "gold": {"red", "silver"},
        "silver": {"cyan", "blue", "gold"},
    }
    companions = companion_families.get(primary_color, {"silver"})
    line_options = _split_title_balanced_lines(title_text)
    single_opts = [ls for ls in line_options if len(ls) == 1]
    two_line_opts = [ls for ls in line_options if len(ls) == 2]

    # Hard-exclude illegible, Pokéball-like, ASCII-letter-art, or thin hollow fonts over live artwork
    excluded_prefixes = (
        "3d-fade", "eternity", "colorrounded", "broadway", "defleppard",
        "fraktur", "deathstar", "font 57", "raster", "fbr ", "thickoutline",
        "pinnacle", "amazon ",
    )

    # Weight every curated readable .TDF font across 3 intrinsic factors:
    #   1) color_weight  (match to real box-art logo primary/secondary ink color)
    #   2) style_weight  (match to real box-art logo typography DNA: blood_gritty, heavy_chiseled, sleek_scifi, etc.)
    #   3) legib_weight  (solid opaque block density over live artwork)
    solid_glyphs = set("█▓▒░▀▄▌▐■")
    scored_fonts: list[tuple[float, TdfFont]] = []
    for f in tdf_fonts.values():
        low_name = f.name.strip().lower()
        if low_name == "block" or low_name.startswith(excluded_prefixes):
            continue
        fam = _classify_tdf_font_color(f)
        if fam == primary_color:
            color_w = 1.40  # Exact match to box-art logo primary color!
        elif fam == "adaptive":
            color_w = 1.28  # Adaptive Block .TDF font tinted directly with box-art logo gradient!
        elif secondary_color and fam == secondary_color:
            color_w = 1.15  # Exact match to box-art logo secondary color
        elif fam in companions:
            color_w = 0.85  # Harmonious companion palette
        else:
            continue

        # Typography style match driven by the box-art logo DNA
        fstyles = _get_tdf_font_styles(f.name)
        if target_style:
            if target_style == fstyles[0]:
                style_w = 1.45  # Exact primary typography match
            elif target_style in fstyles:
                style_w = 1.22  # Secondary compatible typography style
            elif "playful_bicolor" in fstyles and target_style in ("blood_gritty", "heavy_chiseled", "sleek_scifi", "medieval_serif"):
                style_w = 0.35  # Strongly reject Pokéball / rainbow cartoon fonts on serious/metal/blood logos!
            else:
                style_w = 0.72
        else:
            # Even without box art, never let playful Pokéball/rainbow fonts outrank classic 90s fonts by accident
            style_w = 0.55 if fstyles[0] == "playful_bicolor" else 1.0

        # Solid block legibility over live artwork
        solid_cnt = 0
        nonspace_cnt = 0
        for g in f.glyphs.values():
            for row in g.rows:
                for ch, _ in row:
                    if ch != " ":
                        nonspace_cnt += 1
                        if ch in solid_glyphs:
                            solid_cnt += 1
        solid_ratio = solid_cnt / float(max(1, nonspace_cnt))
        low_name = f.name.lower()
        if solid_ratio < 0.35 or low_name == "raster" or low_name.startswith(("fbr ", "amazon ")):
            legib_w = 0.65
        else:
            legib_w = 1.0

        scored_fonts.append((color_w * style_w * legib_w, f))

    if not scored_fonts:
        scored_fonts = [(1.0, f) for f in tdf_fonts.values()]

    def _eval_single(h_cap: int) -> list[tuple[float, list[tuple[TdfFont, str, int]]]]:
        out: list[tuple[float, list[tuple[TdfFont, str, int]]]] = []
        for font_w, f in scored_fonts:
            for (ln,) in single_opts:
                if not _font_supports_text(f, ln):
                    continue
                for tighten in (0, 1):
                    w, h = measure_tdf_word(f, ln, tighten=tighten)
                    if 0 < w <= max_w and 0 < h <= h_cap:
                        w_fill = w / float(max_w)
                        h_fill = h / float(max(1, h_cap))
                        fit_score = 0.55 * w_fill + 0.45 * h_fill
                        out.append((fit_score * font_w, [(f, ln, tighten)]))
                        break
        return out

    # On 80x25 full-canvas posters, strongly prefer ONE sleek bold horizontal banner across the top sky
    # so 70%+ of the canvas remains wide open for the box-art illustration!
    if prefer_single_line:
        single_cands = _eval_single(max_h)
        strong_single = [
            item for item in single_cands
            if measure_tdf_word(item[1][0][0], item[1][0][1], tighten=item[1][0][2])[1] >= 4
            and measure_tdf_word(item[1][0][0], item[1][0][1], tighten=item[1][0][2])[0] >= int(max_w * 0.40)
        ]
        if strong_single:
            strong_single.sort(key=lambda item: item[0], reverse=True)
            return strong_single[0][1]

    # Candidate layouts: (score, [(font, line_str, tighten), ...])
    candidates: list[tuple[float, list[tuple[TdfFont, str, int]]]] = _eval_single(max_h)

    # Allow 2-line layouts (for 40x25 split panels or very long multi-word 80x25 titles)
    two_h_cap = max(max_h, 9) if prefer_single_line else max_h
    for font_w, f in scored_fonts:
        for lines in two_line_opts:
            if not all(_font_supports_text(f, ln) for ln in lines):
                continue
            for tighten in (0, 1):
                dims = [measure_tdf_word(f, ln, tighten=tighten) for ln in lines]
                widths = [w for w, _ in dims]
                heights = [h for _, h in dims]
                if any(w <= 0 or w > max_w or h <= 0 for w, h in dims):
                    continue
                total_h = sum(heights) + 1  # Always 1-row gap between stacked lines
                if total_h > two_h_cap:
                    continue
                w_fill = max(widths) / float(max_w)
                avg_w_fill = (sum(widths) / len(widths)) / float(max_w)
                h_fill = sum(heights) / float(max(1, two_h_cap - 1))
                balance = min(widths) / max(1, max(widths))
                fit_score = (0.42 * w_fill + 0.18 * avg_w_fill + 0.40 * h_fill) * (0.85 + 0.15 * balance)
                candidates.append((fit_score * font_w * 1.12, [(f, ln, tighten) for ln in lines]))

    # Mixed 2-line layouts (bold top font + compact 3-4 row second font)
    if two_line_opts:
        compact_fonts = [(fw, f) for fw, f in scored_fonts if f.sample_height <= 4]
        for l1, l2 in two_line_opts:
            for fw1, f1 in scored_fonts:
                if f1.sample_height < 4 or not _font_supports_text(f1, l1):
                    continue
                best_t1 = None
                for t1 in (0, 1):
                    w1, h1 = measure_tdf_word(f1, l1, tighten=t1)
                    if 0 < w1 <= max_w and 0 < h1 <= two_h_cap - 4:
                        best_t1 = (w1, h1, t1)
                        break
                if not best_t1:
                    continue
                w1, h1, t1 = best_t1
                rem_h = two_h_cap - h1 - 1
                for fw2, f2 in compact_fonts:
                    if not _font_supports_text(f2, l2):
                        continue
                    for t2 in (0, 1):
                        w2, h2 = measure_tdf_word(f2, l2, tighten=t2)
                        if 0 < w2 <= max_w and 0 < h2 <= rem_h:
                            w_fill = max(w1, w2) / float(max_w)
                            avg_w_fill = ((w1 + w2) * 0.5) / float(max_w)
                            h_fill = (h1 + h2) / float(max(1, two_h_cap - 1))
                            fit_score = 0.42 * w_fill + 0.18 * avg_w_fill + 0.40 * h_fill
                            candidates.append((fit_score * ((fw1 * 0.7) + (fw2 * 0.3)), [(f1, l1, t1), (f2, l2, t2)]))
                            break

    if not candidates:
        return []

    candidates.sort(key=lambda item: item[0], reverse=True)
    return candidates[0][1]


def _analyze_artwork_palette(c: AnsiCanvas, x0: int, y0: int, w: int, h: int, theme_key: str) -> dict[str, Any]:
    """Inspect the rendered VGA artwork's actual color distribution and return its palette family + custom gradient."""
    counts: dict[str, int] = {"red": 0, "green": 0, "blue": 0, "cyan": 0, "purple": 0, "gold": 0, "silver": 0}
    color_to_family = {
        4: "red", 12: "red",
        2: "green", 10: "green",
        1: "blue", 9: "blue",
        3: "cyan", 11: "cyan",
        5: "purple", 13: "purple",
        6: "gold", 14: "gold",
        7: "silver", 15: "silver",
    }
    for y in range(max(0, y0), min(c.h, y0 + h)):
        for x in range(max(0, x0), min(c.w, x0 + w)):
            ch, fg, bg = c.cells[y][x]
            if ch != " " and fg in color_to_family:
                counts[color_to_family[fg]] += 2 if fg >= 8 else 1
            if bg in color_to_family:
                counts[color_to_family[bg]] += 1

    theme_bias = {
        "pirate_adventure": "purple",
        "gothic_mystery": "purple",
        "space_opera": "cyan",
        "metropolis_sim": "cyan",
        "hellfire": "red",
        "horror_blood": "red",
        "tactical_war": "green",
        "fantasy_rpg": "gold",
        "desert_strategy": "gold",
    }.get(theme_key)
    if theme_bias:
        total_colored = sum(counts.values())
        counts[theme_bias] += max(12, total_colored // 8)

    vibrant = {k: v for k, v in counts.items() if k != "silver"}
    best_family = max(vibrant, key=lambda k: vibrant[k]) if max(vibrant.values()) > 0 else "silver"
    pal = dict(_TDF_PALETTE_FAMILIES[best_family])
    pal["family"] = best_family
    return pal


def _draw_tdf_title_plan(
    c: AnsiCanvas,
    plan: list[tuple[TdfFont, str, int]],
    *,
    canvas_w: int,
    max_y: int,
    gradient: list[tuple[int, int]],
) -> int:
    """Draw a maximized 1-line or 2-line .TDF title cleanly over the background artwork."""
    if not plan:
        return 0
    dims = [measure_tdf_word(f, ln, tighten=t) for f, ln, t in plan]
    total_h = sum(h for _, h in dims)
    gap = 1 if len(plan) == 2 else 0
    y = 0
    for idx, ((f, ln, t), (tw, th)) in enumerate(zip(plan, dims)):
        ox = max(1, (canvas_w - tw) // 2)
        c.draw_tdf_word(
            f,
            ox,
            y,
            ln,
            tighten=t,
            block_gradient=gradient,
            add_shadow=True,
            clip_x1=canvas_w,
        )
        y += th + (gap if idx == 0 else 0)
    return y


def render_image_master_ansi(
    *,
    image_bytes: bytes,
    title: str,
    year: str | None = None,
    genres: list[str] | tuple[str, ...] | None = None,
    developer: str | None = None,
    publisher: str | None = None,
    notes: str = "",
    max_players: str | int | None = None,
    play_mode: str | None = None,
    series: str | None = None,
    controls: str = "",
    layout: str = "full80",
    title_style: str = "thedraw",
    collection_root: str = "",
    catalog_title: str = "",
    box_art_path: str | None = None,
    logo_dna: dict[str, Any] | None = None,
) -> bytes:
    """Composite a mastered AI VGA illustration with box-art-logo-matched 1990s TheDraw .TDF typography."""
    clean_title = (title or "Unknown").strip()
    logo_title = _short_logo_title(clean_title)
    g_list = [str(g).strip() for g in (genres or []) if str(g).strip()]
    seed = _det_hash(clean_title + (year or ""))
    theme_key = _classify_theme(clean_title, notes, g_list, series or "")
    th = _THEMES[theme_key]
    tdf_fonts = load_tdf_fonts()
    yr_s = (year or "").strip()
    dev_s = (developer or "").strip()

    # Extract typography & ink color DNA directly from the game's actual eXoDOS Clear Logo / Box Art!
    resolved_logo_dna = logo_dna or analyze_box_art_logo_dna(
        collection_root=collection_root,
        title=clean_title,
        catalog_title=catalog_title,
        box_art_path=box_art_path,
    )

    ser_low = (series or "").lower()
    audio_tags = []
    if "win3" in ser_low or "s3" in ser_low:
        audio_tags.append("Win3.1 S3/SB16")
    else:
        if "mt-32" in ser_low:
            audio_tags.append("MT-32")
        if "sound canvas" in ser_low:
            audio_tags.append("SC-55")
        if "gravis ultrasound" in ser_low:
            audio_tags.append("GUS")
        audio_tags.append("SB/AdLib")
    audio_str = "/".join(audio_tags[:2])

    c = AnsiCanvas(80, 25)

    if layout == "split40":
        paint_image_bytes_to_canvas(c, image_bytes, 0, 0, 40, 22)
        art_pal = _analyze_artwork_palette(c, 0, 8, 40, 14, theme_key)
        logo_fam = (resolved_logo_dna or {}).get("primary") or art_pal["family"]
        grad = _TDF_PALETTE_FAMILIES.get(logo_fam, art_pal)["gradient"]
        if title_style != "integrated":
            # Compact 1-line or 2-line .TDF header across top sky (max 9 rows so lower art shines!)
            plan = _pick_maximized_tdf_layout(
                tdf_fonts,
                logo_title,
                logo_fam,
                max_w=38,
                max_h=9,
                prefer_single_line=False,
                logo_dna=resolved_logo_dna,
                seed=seed,
            )
            if plan:
                _draw_tdf_title_plan(c, plan, canvas_w=40, max_y=9, gradient=grad)
            else:
                rib = f"═ {logo_title[:32]} ═"
                c.text(max(1, (40 - len(rib)) // 2), 2, rib, fg=art_pal["accent_fg"], bg=0, keep_bg=True)

        c.rect(0, 22, 40, 3, " ", 7, 0)
        c.text(0, 22, "░▒▓" + ("═" * 34) + "▓▒░", fg=th["frame_dim"], bg=0)
        tag = clean_title[:36].upper()
        c.text(max(1, (40 - len(tag)) // 2), 23, tag, fg=art_pal["accent_fg"], bg=0)
        sig = f"{yr_s} {dev_s[:28]}".strip()[:38]
        c.text(max(1, (40 - len(sig)) // 2), 24, sig, fg=7, bg=0)

        _draw_right_acid_dossier(
            c,
            title=clean_title,
            year=yr_s,
            genres=g_list,
            developer=dev_s,
            publisher=publisher or "",
            notes=notes,
            max_players=str(max_players) if max_players not in (None, "") else "1",
            play_mode=play_mode or "Single Player",
            series=series or "",
            controls=controls,
            frame_fg=th["frame_fg"],
            frame_dim=th["frame_dim"],
            spec_bg=art_pal["spec_bg"],
            accent_fg=art_pal["accent_fg"],
        )
    else:
        # Full-width 80x25 DOS VGA ANSI poster with box-art-logo-matched TheDraw (.TDF) typography!
        paint_image_bytes_to_canvas(c, image_bytes, 0, 0, 80, 24)
        art_pal = _analyze_artwork_palette(c, 0, 8, 80, 16, theme_key)
        logo_fam = (resolved_logo_dna or {}).get("primary") or art_pal["family"]
        grad = _TDF_PALETTE_FAMILIES.get(logo_fam, art_pal)["gradient"]
        if title_style != "integrated":
            # Sleek 1-line full-width .TDF banner across top sky (up to 8 rows for short <=5-char logos like DOOM/BLOOD)
            h_cap = 8 if len(logo_title) <= 5 else 6
            plan = _pick_maximized_tdf_layout(
                tdf_fonts,
                logo_title,
                logo_fam,
                max_w=76,
                max_h=h_cap,
                prefer_single_line=True,
                logo_dna=resolved_logo_dna,
                seed=seed,
            )
            if plan:
                _draw_tdf_title_plan(c, plan, canvas_w=80, max_y=9, gradient=grad)
            else:
                rib = f"═══ {logo_title[:50]} ═══"
                c.text(max(2, (80 - len(rib)) // 2), 1, rib, fg=15, bg=0)

        bar_bg = art_pal["spec_bg"]
        c.rect(0, 24, 80, 1, " ", 15, bar_bg)
        parts = [clean_title.upper()]
        meta_bits = [b for b in (yr_s, dev_s[:22]) if b]
        if meta_bits:
            parts.append(" · ".join(meta_bits))
        parts.append(audio_str)
        bar = f" ░▒▓ {'  |  '.join(parts)} ▓▒░ "
        if len(bar) > 78:
            bar = f" ░▒▓ {clean_title[:36].upper()} ({yr_s or 'DOS'}) · {audio_str} ▓▒░ "
        c.text(max(0, (80 - len(bar)) // 2), 24, bar[:80], fg=14, bg=bar_bg)

    return c.encode_msdos_ansi()


def is_gemini_image_model(model_name: str) -> bool:
    low = (model_name or "").strip().lower()
    return ("-image" in low) or ("nano-banana" in low)


# =============================================================================
# 5. Optional AI Master ANSI Artist (Gemini Image-to-ANSI + Multimodal LLM)
# =============================================================================

_AI_SYSTEM_PROMPT = """You are a legendary 1994 BBS/demoscene ANSI artist from ACiD Productions and iCE Advertisements.
Given a classic MS-DOS game's metadata (and its original box art image if attached!), design a UNIQUE, STYLISTIC, ART-DRIVEN 1990s ANSI scene capturing the iconic spirit, characters, color palette, and visual hook of the game's box art and world.

Return ONLY valid JSON matching this exact schema:
{
  "theme": one of ["hellfire","horror_blood","gothic_mystery","space_opera","pirate_adventure","cyber_action","metropolis_sim","fantasy_rpg","desert_strategy","tactical_war","turbo_racing","arcade_neon"],
  "sky": one of ["hellfire","blood_mist","cosmic_nebula","moonlit_ocean","gothic_storm","cyber_grid","metropolis_dusk","arcane_void","desert_sunset","tactical_crt","sunset_highway","emerald_canopy"],
  "midground": one of ["none","volcanic_peaks","city_skyline","cyber_skyline","gothic_mansion","ringed_world","castle_battlements"],
  "tdf_font": exact name from the available TheDraw .TDF fonts list that best fits the game's personality,
  "title_line1": short punchy upper-case main word (<= 9 chars; NEVER split a single word in half across line1/line2),
  "title_line2": optional whole-word subtitle ONLY if part of the real game title (<= 14 chars, else ""),
  "tagline": evocative 90s box tagline (<= 34 chars),
  "controls": concise DOS controls hint (<= 68 chars, e.g. "Arrows: Move | Ctrl: Fire | Space: Use"),
  "hero_y": integer 10..12,
  "hero_rows": array of 9 to 11 strings, EACH 28..36 chars wide, drawing a DETAILED, RECOGNIZABLE 1990s ANSI centerpiece directly inspired by the game's box art using single-char symbols mapped in hero_palette (spaces are transparent!),
  "hero_palette": object mapping 8 to 14 distinct single-char symbols used in hero_rows to [cp437_char, fg_0_to_15, bg_0_to_15_or_minus1_for_transparent]
}

CRITICAL ARTISTRY RULES (1990s BBS ANSI master craft):
- If a box art image is attached, draw directly from its iconic centerpiece silhouette, dramatic lighting, and color scheme!
- Use CP437 half-blocks ("▀", "▄", "▌", "▐") with BOTH fg and bg colors for double-resolution curved silhouettes, sharp horns, wings, helmets, swords, ships, or visors!
- Use CP437 dither/shading ramps ("█", "▓", "▒", "░") to sculpt specular highlights, metallic bevels, glowing eyes, fire, and deep shadows!
- IBM VGA color indices: 0=Black, 1=Blue, 2=Green, 3=Cyan, 4=Red, 5=Magenta, 6=Brown/Amber, 7=LightGray, 8=DarkGray, 9=BrightBlue, 10=BrightGreen, 11=BrightCyan, 12=BrightRed, 13=BrightMagenta, 14=Yellow, 15=White."""


def _gemini_thinking_config(model_name: str) -> dict[str, Any] | None:
    """Return a fast, timeout-safe thinkingConfig tailored to the Gemini model generation."""
    low = model_name.lower()
    if "lite" in low:
        return None
    if any(tok in low for tok in ("gemini-3.8", "gemini-3.7", "gemini-3.6", "flash-latest", "gemini-2.5")):
        return {"thinkingBudget": 0}
    if any(tok in low for tok in ("gemini-3", "gemini-4", "pro-latest")):
        return {"thinkingLevel": "LOW"}
    return None


def _call_gemini_once(
    *,
    api_key: str,
    model_name: str,
    user_prompt: str,
    thinking_cfg: dict[str, Any] | None,
    box_art_inline: tuple[str, str] | None = None,
    timeout: int = 75,
) -> str:
    mdl = model_name.strip()
    if mdl.startswith("models/"):
        mdl = mdl[len("models/"):]
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{mdl}:generateContent?key={api_key}"
    gen_cfg: dict[str, Any] = {
        "temperature": 0.85,
        "maxOutputTokens": 8192,
        "responseMimeType": "application/json",
    }
    if thinking_cfg is not None:
        gen_cfg["thinkingConfig"] = thinking_cfg
    user_parts: list[dict[str, Any]] = []
    if box_art_inline is not None:
        mime, b64 = box_art_inline
        user_parts.append({"inlineData": {"mimeType": mime, "data": b64}})
    user_parts.append({"text": user_prompt})
    body = {
        "system_instruction": {"parts": [{"text": _AI_SYSTEM_PROMPT}]},
        "contents": [{"role": "user", "parts": user_parts}],
        "generationConfig": gen_cfg,
    }
    req = urllib.request.Request(
        url,
        data=json.dumps(body).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        payload = json.loads(resp.read().decode("utf-8"))
    parts = payload["candidates"][0]["content"]["parts"]
    answer_parts = [p.get("text", "") for p in parts if not p.get("thought") and p.get("text")]
    if not answer_parts:
        answer_parts = [p.get("text", "") for p in parts if p.get("text")]
    return "".join(answer_parts)


def _call_gemini_image_once(
    *,
    api_key: str,
    model_name: str,
    image_prompt: str,
    box_art_inline: tuple[str, str] | None = None,
    timeout: int = 90,
) -> bytes:
    """Invoke a Gemini Image model (gemini-3-pro-image / nano-banana-3 / flash-image) and return raw image bytes."""
    mdl = model_name.strip()
    if mdl.startswith("models/"):
        mdl = mdl[len("models/"):]
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{mdl}:generateContent?key={api_key}"
    user_parts: list[dict[str, Any]] = []
    if box_art_inline is not None:
        mime, b64 = box_art_inline
        user_parts.append({"inlineData": {"mimeType": mime, "data": b64}})
    user_parts.append({"text": image_prompt})
    body = {
        "contents": [{"role": "user", "parts": user_parts}],
        "generationConfig": {"responseModalities": ["IMAGE"]},
    }
    req = urllib.request.Request(
        url,
        data=json.dumps(body).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        payload = json.loads(resp.read().decode("utf-8"))
    parts = payload["candidates"][0]["content"]["parts"]
    for p in parts:
        inline = p.get("inlineData") or p.get("inline_data")
        if inline and inline.get("data"):
            return base64.b64decode(inline["data"])
    raise RuntimeError(f"Gemini image model ({mdl}) returned no image data.")


def _short_logo_title(title: str) -> str:
    clean = re.sub(r"\s*\(\d{4}\)\s*$", "", (title or "DOS")).strip()
    if ", The" in clean:
        clean = "The " + clean.replace(", The", "").strip()
    for pfx in ("the secret of ", "the legend of ", "the chronicles of "):
        if clean.lower().startswith(pfx):
            clean = clean[len(pfx):].strip()
            break
    if ":" in clean and len(clean) > 16:
        head = clean.split(":", 1)[0].strip()
        if len(head) >= 4:
            clean = head
    if clean.lower().startswith("the ") and len(clean.split()) >= 3:
        clean = clean[4:].strip()
    return clean.upper()[:26]


def _build_image_to_ansi_prompt(
    game_info: dict[str, Any],
    has_box_art: bool,
    layout: str,
    title_style: str = "thedraw",
) -> str:
    title = game_info.get("title") or "Unknown"
    logo_words = _short_logo_title(title)
    year = game_info.get("year") or "1990s"
    genres = ", ".join(game_info.get("genres") or []) or "MS-DOS"
    dev = game_info.get("developer") or ""
    notes = (game_info.get("notes") or "")[:500]
    box_clause = (
        "Use the original MS-DOS game box art directly as your visual inspiration — capture its unmistakable iconic character/emblem, silhouette, lighting drama, and signature colors, re-imagined cleanly as retro IBM VGA pixel/ANSI art. "
        if has_box_art
        else ""
    )

    if title_style == "integrated":
        title_block = (
            f"- Paint ONLY the iconic game title \"{logo_words}\" across the dark upper 28% sky in chunky, solid, high-contrast retro pixel lettering with a crisp dark drop shadow, clear breathing space between letters, and ZERO other text, subtitles, publisher logos, stickers, or borders."
        )
    else:
        title_block = (
            "- ZERO text, ZERO letters, ZERO words, ZERO logos, ZERO watermarks, ZERO borders or frames anywhere in the image.\n"
            "- Reserve the top 28% of the frame as clean, dark atmospheric sky matching the box cover's mood (pure pitch black, deep midnight indigo, or deep dark void — NEVER muddy dark gray fog!) extending cleanly behind the hero's upper silhouette for maximum high contrast, so an authentic 1990s TheDraw ANSI title banner sits cleanly over the top."
        )

    return (
        f"Create a breathtaking 1990s MS-DOS IBM VGA pixel/ANSI illustration tribute to the classic DOS game '{title}' ({year}, {genres}"
        + (f", by {dev}" if dev else "")
        + ").\n"
        f"{box_clause}Game synopsis: {notes}\n\n"
        "COMPOSITION & STRICT 1990s MASTER ANSI PIXEL-ART RULES:\n"
        "- Aspect Ratio & Framing: PORTRAIT 3:4 bold single-subject centered composition (ONE huge unmistakable focal subject/hero filling 75% of the frame with at most 2 bold supporting silhouettes at the bottom corners; NO wide distant landscapes and NO cluttered crowds of tiny background figures) designed to convert razor-sharply into low-res half-block CP437 ANSI art.\n"
        f"{title_block}\n"
        "- Strict IBM VGA palette look: bold saturated colors (pitch black, deep blue, bright cyan, bright yellow, amber/brown, crimson/bright red, magenta, lime green, crisp white), hard-edged cel-shaded silhouettes, dramatic rim lighting, and crisp retro pixel dithering.\n"
        "- NO photographic grain, NO muddy brown-gray oil blur, NO tiny illegible clutter."
    )


def find_antigravity_cli() -> str | None:
    """Locate the installed Google Antigravity CLI (`agy`) binary."""
    home = os.path.expanduser("~")
    local_app_data = os.environ.get("LOCALAPPDATA") or os.path.join(home, "AppData", "Local")
    candidates = [
        shutil.which("agy"),
        os.path.join(local_app_data, "agy", "bin", "agy.exe"),
        os.path.join(home, ".local", "bin", "agy.exe"),
        os.path.join(home, ".local", "bin", "agy"),
        "/opt/homebrew/bin/agy",
        "/usr/local/bin/agy",
    ]
    for cand in candidates:
        if cand and os.path.isfile(cand) and os.access(cand, os.X_OK):
            return cand
    return None


def _scan_agy_brain_images(brain_dir: str, min_mtime: float | None = None) -> dict[str, tuple[float, int]]:
    """Return {path: (mtime, size)} for generated images inside ~/.gemini/antigravity-cli/brain.

    When ``min_mtime`` is given, skips top-level conversation folders untouched before
    ``min_mtime - 5.0`` so polling checks only active sessions instead of walking the
    entire historical brain tree every 0.5s.
    """
    found: dict[str, tuple[float, int]] = {}
    if not os.path.isdir(brain_dir):
        return found
    try:
        top_entries = list(os.scandir(brain_dir))
    except OSError:
        return found
    for entry in top_entries:
        if entry.name == ".system_generated":
            continue
        try:
            if not entry.is_dir(follow_symlinks=False):
                continue
            if min_mtime is not None:
                st_dir = entry.stat(follow_symlinks=False)
                if st_dir.st_mtime < min_mtime - 5.0:
                    continue
        except OSError:
            continue
        for root, dirs, files in os.walk(entry.path):
            dirs[:] = [d for d in dirs if d != ".system_generated"]
            for fn in files:
                low = fn.lower()
                if not (low.endswith(".jpg") or low.endswith(".jpeg") or low.endswith(".png")):
                    continue
                p = os.path.join(root, fn)
                try:
                    st = os.stat(p)
                    if st.st_size >= 16_384 and (min_mtime is None or st.st_mtime >= min_mtime - 1.0):
                        found[p] = (st.st_mtime, st.st_size)
                except OSError:
                    continue
    return found


def _call_antigravity_cli_image(
    *,
    agy_model: str,
    game_info: dict[str, Any],
    box_art_path: str | None,
    layout: str,
    title_style: str = "thedraw",
    timeout: int = 110,
    concurrent_safe: bool = False,
) -> tuple[bytes, str]:
    """Use the user's signed-in Antigravity CLI (`agy -p`) + Nano Banana subscription to generate the DOS VGA illustration."""
    agy_bin = find_antigravity_cli()
    if not agy_bin:
        install_cmd = (
            "irm https://antigravity.google/cli/install.ps1 | iex"
            if sys.platform == "win32"
            else "curl -fsSL https://antigravity.google/cli/install.sh | bash"
        )
        raise RuntimeError(
            f"Antigravity CLI (agy) is not installed. Run in Terminal: {install_cmd}"
        )

    art_brief = _build_image_to_ansi_prompt(
        game_info,
        has_box_art=bool(box_art_path),
        layout=layout,
        title_style=title_style,
    )
    aspect_hint = "3:4 (portrait vertical)"
    box_ref = (
        f"Reference box art file on disk (inspect with read_file ONLY as visual inspiration to capture its iconic subject, pose, mood, and colors — generate a FRESH clean retro pixel-art tribute from scratch; do NOT copy painted crowds or pass the raw painted cover as an image-to-image trace): {box_art_path}\n"
        if box_art_path
        else ""
    )
    cli_prompt = (
        "TASK: Invoke the `image-generator` subagent (powered by Nano Banana) ONCE — single pass only, "
        "do NOT run multiple refinement/critique iterations — to generate ONE image with the brief below, "
        "then reply immediately with ONLY the absolute saved image file path.\n\n"
        f"Required Aspect Ratio: {aspect_hint}\n"
        f"{box_ref}\n"
        f"IMAGE BRIEF:\n{art_brief}"
    )

    mdl_tokens = (agy_model or "gemini-4-neon-high").strip().split()
    mdl = mdl_tokens[0] if mdl_tokens else "gemini-4-neon-high"
    cmd = [
        agy_bin,
        "-p", cli_prompt,
        "--model", mdl,
        "--dangerously-skip-permissions",
        "--disable-slash-commands",
        "--print-timeout", f"{timeout}s",
    ]
    if box_art_path:
        cmd.extend(["--add-dir", os.path.dirname(box_art_path)])

    brain_dir = os.path.expanduser("~/.gemini/antigravity-cli/brain")
    t_start = time.time()
    before_imgs = {} if concurrent_safe else _scan_agy_brain_images(brain_dir, min_mtime=t_start - 10.0)

    env = os.environ.copy()
    agy_dir = os.path.dirname(agy_bin)
    local_bin = os.path.expanduser("~/.local/bin")
    path_entries = [p for p in env.get("PATH", "").split(os.pathsep) if p]
    for extra in (agy_dir, local_bin):
        if extra and os.path.isdir(extra) and extra not in path_entries:
            path_entries.insert(0, extra)
    env["PATH"] = os.pathsep.join(path_entries)

    popen_kwargs: dict[str, Any] = {
        "stdout": subprocess.PIPE,
        "stderr": subprocess.PIPE,
        "text": True,
        "encoding": "utf-8",
        "errors": "replace",
        "env": env,
    }
    if sys.platform == "win32":
        popen_kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)

    proc = subprocess.Popen(cmd, **popen_kwargs)

    detected_path: str | None = None
    detected_at: float | None = None

    if concurrent_safe:
        # In multi-worker batch mode, wait strictly for this subprocess's stdout
        # so sibling concurrent `agy` jobs never steal each other's brain images.
        try:
            out_txt, err_txt = proc.communicate(timeout=timeout + 5)
        except subprocess.TimeoutExpired:
            proc.terminate()
            try:
                out_txt, err_txt = proc.communicate(timeout=4)
            except subprocess.TimeoutExpired:
                proc.kill()
                out_txt, err_txt = proc.communicate()
    else:
        try:
            while True:
                rc = proc.poll()
                now = time.time()
                # Check for newly created Nano Banana image inside agy's brain dir
                current_imgs = _scan_agy_brain_images(brain_dir, min_mtime=t_start)
                new_imgs = [
                    (mtime, p)
                    for p, (mtime, _sz) in current_imgs.items()
                    if p not in before_imgs and mtime >= t_start - 1.0
                ]
                if new_imgs:
                    new_imgs.sort(reverse=True)
                    newest_path = new_imgs[0][1]
                    if newest_path != detected_path:
                        detected_path = newest_path
                        detected_at = now
                    elif rc is None and detected_at is not None and (now - detected_at) >= 12.0:
                        # Nano Banana already wrote the finished image >12s ago; avoid waiting for extra critique passes!
                        proc.terminate()
                        try:
                            proc.wait(timeout=4)
                        except subprocess.TimeoutExpired:
                            proc.kill()
                        break

                if rc is not None:
                    break
                if (now - t_start) > timeout + 5:
                    proc.terminate()
                    try:
                        proc.wait(timeout=4)
                    except subprocess.TimeoutExpired:
                        proc.kill()
                    break
                time.sleep(0.5)
        finally:
            out_txt = ""
            err_txt = ""
            try:
                out_txt, err_txt = proc.communicate(timeout=3)
            except Exception:
                pass

    combined = f"{out_txt}\n{err_txt}"
    if "Authentication required" in combined or "Please sign in" in combined:
        raise RuntimeError("Antigravity CLI needs sign-in once. Run 'agy login' in Terminal, then retry.")

    # 1) Prefer any explicit existing image path echoed by agy stdout or stderr (Windows + POSIX)
    for m in re.finditer(r"((?:[A-Za-z]:[\\/]|/)[^\s\"'<>|`()\[\]]+\.(?:jpg|jpeg|png))", combined, flags=re.IGNORECASE):
        cand = m.group(1).rstrip(".,);:")
        if os.path.isfile(cand) and os.path.normcase(os.path.abspath(cand)) != (os.path.normcase(os.path.abspath(box_art_path)) if box_art_path else ""):
            detected_path = cand

    # 2) Final re-scan of agy brain dir in single-worker mode in case file landed right as process exited
    if not concurrent_safe and (not detected_path or not os.path.isfile(detected_path)):
        after_imgs = _scan_agy_brain_images(brain_dir, min_mtime=t_start)
        new_imgs = [
            (mtime, p)
            for p, (mtime, _sz) in after_imgs.items()
            if p not in before_imgs and mtime >= t_start - 1.0
        ]
        if new_imgs:
            new_imgs.sort(reverse=True)
            detected_path = new_imgs[0][1]

    if not detected_path or not os.path.isfile(detected_path):
        snippet = " ".join((err_txt or out_txt).splitlines()).strip()[:200]
        raise RuntimeError(f"Antigravity CLI did not produce an image. {snippet}")

    with open(detected_path, "rb") as fh:
        raw_img = fh.read()
    return raw_img, f"agy/{mdl} + Nano Banana"


def _extract_json_object(text: str) -> dict[str, Any]:
    s = text.strip()
    if s.startswith("```"):
        s = re.sub(r"^```(?:json)?\s*", "", s)
        s = re.sub(r"\s*```$", "", s)
    start = s.find("{")
    end = s.rfind("}")
    if start == -1 or end == -1 or end <= start:
        raise ValueError("AI response did not contain a JSON object")
    return json.loads(s[start : end + 1])


def generate_ai_ansi_art(
    *,
    provider: str,
    api_key: str,
    model: str,
    endpoint: str,
    game_info: dict[str, Any],
    dosname: str = "",
    collection_root: str = "",
    catalog_title: str = "",
    layout: str = "full80",
    title_style: str = "thedraw",
    cache_dir: str | None = None,
    concurrent_safe: bool = False,
) -> tuple[bytes, dict[str, Any]]:
    """Invoke Gemini Image-to-ANSI or Multimodal LLM (with eXoDOS box art) to craft a bespoke 90s ANSI scene."""
    fonts = sorted(load_tdf_fonts().keys())
    box_art_path = find_exodos_box_art(collection_root, game_info.get("title") or "", catalog_title)

    prov = (provider or "gemini").strip().lower()
    model_used = ""

    # Path 0: Google Antigravity CLI (`agy`) using the user's Antigravity subscription + Nano Banana!
    if prov in ("agy", "antigravity"):
        raw_img, model_used = _call_antigravity_cli_image(
            agy_model=model,
            game_info=game_info,
            box_art_path=box_art_path,
            layout=layout,
            title_style=title_style,
            timeout=110,
            concurrent_safe=concurrent_safe,
        )
        ansi_bytes = render_image_master_ansi(
            image_bytes=raw_img,
            title=game_info.get("title") or "Unknown",
            year=game_info.get("year"),
            genres=game_info.get("genres") or [],
            developer=game_info.get("developer"),
            publisher=game_info.get("publisher"),
            notes=game_info.get("notes") or "",
            max_players=game_info.get("max_players"),
            play_mode=game_info.get("play_mode"),
            series=game_info.get("series"),
            layout=layout,
            title_style=title_style,
            collection_root=collection_root,
            catalog_title=catalog_title,
            box_art_path=box_art_path,
        )
        cdir = cache_dir or default_ai_cache_dir()
        os.makedirs(cdir, exist_ok=True)
        slug = _game_slug(game_info.get("title") or "game", dosname)
        out_ans = os.path.join(cdir, f"{slug}.ans")
        with open(out_ans, "wb") as fh:
            fh.write(ansi_bytes)
        return ansi_bytes, {"_model_used": model_used, "_mode": "agy_nano_banana", "_box_art_used": bool(box_art_path)}

    box_art_inline = _encode_image_for_gemini(box_art_path) if box_art_path else None

    # Path A: 2-Stage Box-Art-Guided Gemini Image-to-ANSI (gemini-3-pro-image / nano-banana-3 / flash-image)!
    if prov == "gemini" and is_gemini_image_model(model):
        effective_key = (api_key or os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY") or "").strip()
        if not effective_key:
            raise ValueError("Gemini API key is required for Gemini AI ANSI Artist.")
        primary_mdl = model.strip()
        if primary_mdl.startswith("models/"):
            primary_mdl = primary_mdl[len("models/"):]

        img_prompt = _build_image_to_ansi_prompt(
            game_info,
            has_box_art=box_art_inline is not None,
            layout=layout,
            title_style=title_style,
        )
        img_candidates = [primary_mdl]
        for fb in ("gemini-3-pro-image", "gemini-nano-banana-3", "gemini-3.1-flash-image", "gemini-3.1-flash-lite-image"):
            if fb not in img_candidates:
                img_candidates.append(fb)

        raw_img: bytes | None = None
        all_free_tier_429 = True
        last_err = "Gemini Image-to-ANSI request failed."
        for cand in img_candidates:
            try:
                raw_img = _call_gemini_image_once(
                    api_key=effective_key,
                    model_name=cand,
                    image_prompt=img_prompt,
                    box_art_inline=box_art_inline,
                    timeout=90,
                )
                model_used = cand
                break
            except urllib.error.HTTPError as exc:
                detail = ""
                try:
                    err_obj = json.loads(exc.read().decode("utf-8"))
                    detail = err_obj.get("error", {}).get("message", "")
                except Exception:
                    pass
                if exc.code in (401, 403) or (exc.code == 400 and "api key" in detail.lower()):
                    raise RuntimeError(f"Gemini API error ({exc.code}): {detail or exc.reason}") from exc
                if not (exc.code == 429 and "free_tier" in detail.lower()):
                    all_free_tier_429 = False
                last_err = f"Gemini Image error ({exc.code} on {cand}): {detail or exc.reason}"
                continue
            except Exception as exc:
                all_free_tier_429 = False
                last_err = f"Gemini Image error on {cand}: {exc}"
                continue

        if raw_img is None:
            if all_free_tier_429:
                raise RuntimeError(
                    "Image-to-ANSI models require Cloud Billing enabled on your AI Studio key — or check 'Only show models free with my key' in Settings (⌘,)."
                )
            raise RuntimeError(last_err)

        ansi_bytes = render_image_master_ansi(
            image_bytes=raw_img,
            title=game_info.get("title") or "Unknown",
            year=game_info.get("year"),
            genres=game_info.get("genres") or [],
            developer=game_info.get("developer"),
            publisher=game_info.get("publisher"),
            notes=game_info.get("notes") or "",
            max_players=game_info.get("max_players"),
            play_mode=game_info.get("play_mode"),
            series=game_info.get("series"),
            layout=layout,
            title_style=title_style,
            collection_root=collection_root,
            catalog_title=catalog_title,
            box_art_path=box_art_path,
        )
        cdir = cache_dir or default_ai_cache_dir()
        os.makedirs(cdir, exist_ok=True)
        slug = _game_slug(game_info.get("title") or "game", dosname)
        out_ans = os.path.join(cdir, f"{slug}.ans")
        with open(out_ans, "wb") as fh:
            fh.write(ansi_bytes)
        return ansi_bytes, {"_model_used": model_used, "_mode": "image_to_ansi", "_box_art_used": bool(box_art_inline)}

    # Path B: Multimodal Text/Reasoning LLM (with eXoDOS box art attached for visual inspiration!)
    user_prompt = (
        f"Game Title: {game_info.get('title', 'Unknown')}\n"
        f"Year: {game_info.get('year') or 'Unknown'}\n"
        f"Genres: {', '.join(game_info.get('genres') or [])}\n"
        f"Developer: {game_info.get('developer') or 'Unknown'}\n"
        f"Publisher: {game_info.get('publisher') or 'Unknown'}\n"
        f"Series/Audio: {game_info.get('series') or ''}\n"
        f"Synopsis: {(game_info.get('notes') or '')[:600]}\n"
        + ("Original Box Art: ATTACHED ABOVE — study its centerpiece character/emblem, colors, and mood and translate its iconic silhouette into bold DOS VGA CP437 ANSI!\n" if box_art_inline else "")
        + f"\nAvailable real 1990s TheDraw .TDF fonts: {', '.join(fonts[:36])}\n"
        "Craft a stunning, bespoke 1990s TheDraw/ACiD-caliber ANSI artwork JSON blueprint for this game now."
    )

    if prov == "gemini":
        effective_key = (api_key or os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY") or "").strip()
        if not effective_key:
            raise ValueError("Gemini API key is required for Gemini AI ANSI Artist.")
        primary_mdl = (model or "gemini-4-hydrogen").strip()
        if primary_mdl.startswith("models/"):
            primary_mdl = primary_mdl[len("models/"):]

        candidate_models: list[str] = [primary_mdl]
        for fb in ("gemini-4-hydrogen", "gemini-3.5-flash", "gemini-3-flash-preview", "gemini-3.5-flash-lite", "gemini-3.1-flash-lite"):
            if fb not in candidate_models:
                candidate_models.append(fb)

        blueprint: dict[str, Any] | None = None
        last_error: str = "Gemini API request failed."
        for idx, cand in enumerate(candidate_models):
            tcfg = _gemini_thinking_config(cand)
            call_timeout = 35 if idx == 0 else 25
            try:
                text = _call_gemini_once(
                    api_key=effective_key,
                    model_name=cand,
                    user_prompt=user_prompt,
                    thinking_cfg=tcfg,
                    box_art_inline=box_art_inline,
                    timeout=call_timeout,
                )
                blueprint = _extract_json_object(text)
                model_used = cand
                break
            except urllib.error.HTTPError as exc:
                detail = ""
                try:
                    err_obj = json.loads(exc.read().decode("utf-8"))
                    detail = err_obj.get("error", {}).get("message", "")
                except Exception:
                    pass
                if exc.code == 400 and tcfg is not None and "thinking" in detail.lower():
                    try:
                        text = _call_gemini_once(
                            api_key=effective_key,
                            model_name=cand,
                            user_prompt=user_prompt,
                            thinking_cfg=None,
                            box_art_inline=box_art_inline,
                            timeout=call_timeout,
                        )
                        blueprint = _extract_json_object(text)
                        model_used = cand
                        break
                    except Exception as exc2:
                        last_error = f"Gemini API error ({cand}): {exc2}"
                        continue
                if exc.code in (401, 403) or (exc.code == 400 and "api key" in detail.lower()):
                    raise RuntimeError(f"Gemini API error ({exc.code}): {detail or exc.reason}") from exc
                last_error = f"Gemini API error ({exc.code} on {cand}): {detail or exc.reason}"
                continue
            except Exception as exc:
                last_error = f"Gemini request failed on {cand}: {exc}"
                continue

        if blueprint is None:
            raise RuntimeError(last_error)
    else:
        base_url = (endpoint or "http://127.0.0.1:1337/v1").rstrip("/")
        url = base_url if base_url.endswith("/chat/completions") else f"{base_url}/chat/completions"
        mdl = (model or "qwen2.5-coder:14b").strip()
        model_used = mdl
        headers = {"Content-Type": "application/json"}
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"
        body = {
            "model": mdl,
            "temperature": 0.85,
            "messages": [
                {"role": "system", "content": _AI_SYSTEM_PROMPT},
                {"role": "user", "content": user_prompt},
            ],
        }
        req = urllib.request.Request(url, data=json.dumps(body).encode("utf-8"), headers=headers, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=90) as resp:
                payload = json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            detail = ""
            try:
                err_obj = json.loads(exc.read().decode("utf-8"))
                detail = err_obj.get("error", {}).get("message", "")
            except Exception:
                pass
            raise RuntimeError(f"Local LLM error ({exc.code}): {detail or exc.reason}") from exc
        text = payload["choices"][0]["message"]["content"]
        blueprint = _extract_json_object(text)

    blueprint["_model_used"] = model_used
    blueprint["_box_art_used"] = bool(box_art_inline)
    ansi_bytes, _ = render_master_ansi(
        title=game_info.get("title") or "Unknown",
        year=game_info.get("year"),
        genres=game_info.get("genres") or [],
        developer=game_info.get("developer"),
        publisher=game_info.get("publisher"),
        notes=game_info.get("notes") or "",
        source=game_info.get("source"),
        max_players=game_info.get("max_players"),
        play_mode=game_info.get("play_mode"),
        series=game_info.get("series"),
        dosname=dosname,
        ai_blueprint=blueprint,
    )

    cdir = cache_dir or default_ai_cache_dir()
    os.makedirs(cdir, exist_ok=True)
    slug = _game_slug(game_info.get("title") or "game", dosname)
    out_ans = os.path.join(cdir, f"{slug}.ans")
    with open(out_ans, "wb") as fh:
        fh.write(ansi_bytes)

    return ansi_bytes, blueprint

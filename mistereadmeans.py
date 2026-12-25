"""README.ANS generator for MiSTer / MyMenu (Phase D3a / A8 freeze).

Renders an 80-column CP437 ANSI document from eXoDOS metadata for
MyMenu's ``ReadMe=README.ANS`` preview (DOINFOPOPUP).

Layout (two stacked boxes):

* **Double-line box** around title + Year/Source/Players/Mode + Genre +
  Developer + Publisher (closed ╔╗ / ╚╝ frame; ╠═╣ under the title).
* **Single-line box** around the Notes body (and optional Series footer).
  Internal section separators use ├ + 78×─ + ┤ so the rule sits *inside*
  the single box rather than a full-width 80-column bar.

MS-DOS ANSI graphics line discipline (see ``_join_msdos_ansi_lines``):
80-column rows rely on DECAWM auto-wrap — no CR/LF after a full row —
so MyMenu does not paint a blank line between every row. Shorter rows
use CRLF. CP437, trailing reset; no BOM.

Pure stdlib — no new packages.
"""

from __future__ import annotations

import os
import re
import textwrap
import unicodedata


# --- CP437 box-drawing (double) ----------------------------------------------
_D_TL = "\u2554"  # ╔
_D_TR = "\u2557"  # ╗
_D_BL = "\u255a"  # ╚
_D_BR = "\u255d"  # ╝
_D_H = "\u2550"   # ═
_D_V = "\u2551"   # ║
_D_ML = "\u2560"  # ╠
_D_MR = "\u2563"  # ╣

# --- CP437 box-drawing (single) ----------------------------------------------
_S_TL = "\u250c"  # ┌
_S_TR = "\u2510"  # ┐
_S_BL = "\u2514"  # └
_S_BR = "\u2518"  # ┘
_S_H = "\u2500"   # ─
_S_V = "\u2502"   # │
_S_ML = "\u251c"  # ├
_S_MR = "\u2524"  # ┤

# ANSI SGR fragments (no ESC prefix)
_ESC = "\x1b["
_RESET = _ESC + "0m"
_BORDER = _ESC + "1;37;40m"   # bright white on black
_TITLE = _ESC + "1;36;40m"    # bright cyan
_LABEL = _ESC + "1;33;40m"    # bright yellow
_VALUE = _ESC + "0;37;40m"    # white
_BODY = _ESC + "0;37;40m"

# CSI sequences that do not consume a text-mode cell (SGR, DEC private modes, etc.)
_ANSI_CSI_RE = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")

_COLS = 80
_INNER = 78          # between the two vertical bars
_TEXT_WIDTH = 76     # body / field value wrap width
_MAX_BODY_LINES = 18
_TRUNC_MARKER = "[...] (description truncated, see manual)"

# Unicode → ASCII replacements applied before CP437 encode.
_UNICODE_MAP = {
    "\u2018": "'", "\u2019": "'", "\u201a": "'", "\u201b": "'",
    "\u201c": '"', "\u201d": '"', "\u201e": '"',
    "\u2013": "-", "\u2014": "-", "\u2212": "-",
    "\u2026": "...",
    "\u00a0": " ",
    "\u00b7": "*", "\u2022": "*",
    "\u2122": "(TM)", "\u00ae": "(R)", "\u00a9": "(C)",
}


def _strip_controls(text: str) -> str:
    """Drop ASCII controls except TAB/LF/CR. Never allow ESC from metadata."""
    out = []
    for ch in text:
        o = ord(ch)
        if o in (0x09, 0x0A, 0x0D):
            out.append(ch)
        elif o < 0x20 or o == 0x7F:
            continue
        else:
            out.append(ch)
    return "".join(out)


def _transliterate(text: str) -> str:
    chars = []
    for ch in text:
        if ch in _UNICODE_MAP:
            chars.append(_UNICODE_MAP[ch])
            continue
        # Common accented Latin → ASCII base
        decomp = unicodedata.normalize("NFKD", ch)
        base = "".join(c for c in decomp if not unicodedata.combining(c))
        if base and all(ord(c) < 128 for c in base):
            chars.append(base)
        else:
            chars.append(ch)
    return "".join(chars)


def sanitise_text(text: str | None) -> str:
    """Full A8 sanitisation pipeline steps 1–3 (no wrap/encode yet)."""
    if not text:
        return ""
    s = _strip_controls(str(text))
    s = _transliterate(s)
    # Collapse horizontal whitespace runs; keep blank-line paragraphs.
    paragraphs = re.split(r"\r?\n\s*\r?\n", s)
    cleaned = []
    for para in paragraphs:
        line = re.sub(r"[ \t]+", " ", para.replace("\r", "").replace("\n", " ")).strip()
        cleaned.append(line)
    # Re-join paragraphs with a blank line between non-empty ones
    parts = []
    for para in cleaned:
        if para:
            parts.append(para)
        else:
            parts.append("")
    # Drop leading/trailing empty paras
    while parts and parts[0] == "":
        parts.pop(0)
    while parts and parts[-1] == "":
        parts.pop()
    return "\n\n".join(parts)


def _pad(text: str, width: int) -> str:
    if len(text) > width:
        return text[:width]
    return text + (" " * (width - len(text)))


def _centre(text: str, width: int) -> str:
    if len(text) > width:
        text = text[:width]
    pad = width - len(text)
    left = pad // 2
    right = pad - left
    return (" " * left) + text + (" " * right)


def _visual_width(text: str) -> int:
    """Count text-mode cells (CP437 glyphs), ignoring CSI / ESC sequences."""
    return len(_ANSI_CSI_RE.sub("", text))


def _join_msdos_ansi_lines(lines: list[str]) -> str:
    """Join rows the way classic MS-DOS .ANS art expects.

    On an 80-column DOS console (ANSI.SYS / MyMenu), writing the 80th glyph
    auto-wraps the cursor to the next row (DECAWM). Emitting CR and/or LF
    *after* a full-width row advances a second time, which paints a blank
    line between every row — the double-spacing MyMenu showed for our
    earlier LF-only and CRLF outputs.

    Rules:
    * visual width == 80 → no terminator (auto-wrap *is* the line advance)
    * visual width < 80  → CRLF (DOS text standard)
    * visual width > 80  → CRLF (should not happen for our layout; safe fallback)
    """
    parts: list[str] = []
    for line in lines:
        parts.append(line)
        width = _visual_width(line)
        if width != _COLS:
            parts.append("\r\n")
    return "".join(parts)


def _vbar(double: bool) -> str:
    return _D_V if double else _S_V


def _field_row_simple(label: str, value: str, *, double: bool = True) -> str:
    """Build an info row with yellow label and white value, 80 cols total."""
    value = "n/a" if value in (None, "") else str(value)
    v = _vbar(double)
    # After left bar: space + label + value, pad to INNER, right bar.
    label_part = label + ": "
    max_val = _INNER - 1 - len(label_part)  # -1 for the leading space
    if max_val < 0:
        max_val = 0
    val = value if len(value) <= max_val else value[:max_val]
    pad_len = _INNER - 1 - len(label_part) - len(val)
    if pad_len < 0:
        pad_len = 0
    return (
        f"{_BORDER}{v} {_LABEL}{label_part}{_VALUE}{val}{' ' * pad_len}{_BORDER}{v}{_RESET}"
    )


def _combo_info_row(year, source, players, mode, *, double: bool = True) -> str:
    """Year / Source / Players / Mode on one row."""
    year = year or "n/a"
    source = source or "n/a"
    players = players if players not in (None, "") else "n/a"
    mode = mode if mode not in (None, "") else "n/a"
    v = _vbar(double)
    # Sample: " Year: 1995  Source: Commercial  Players: 1  Mode: Single Player"
    parts = [
        ("Year: ", str(year)),
        ("Source: ", str(source)),
        ("Players: ", str(players)),
        ("Mode: ", str(mode)),
    ]
    segs = []
    for i, (lab, val) in enumerate(parts):
        if i:
            segs.append(_VALUE + "  ")
        segs.append(_LABEL + lab + _VALUE + val)
    plain_len = sum(len(lab) + len(val) for lab, val in parts) + 2 * (len(parts) - 1)
    pad = _INNER - 1 - plain_len
    if pad < 0:
        overflow = -pad
        lab, val = parts[-1]
        parts[-1] = (lab, val[: max(0, len(val) - overflow)])
        segs = []
        for i, (lab, val) in enumerate(parts):
            if i:
                segs.append(_VALUE + "  ")
            segs.append(_LABEL + lab + _VALUE + val)
        plain_len = sum(len(lab) + len(val) for lab, val in parts) + 2 * (len(parts) - 1)
        pad = max(0, _INNER - 1 - plain_len)
    return f"{_BORDER}{v} " + "".join(segs) + (" " * pad) + f"{_BORDER}{v}{_RESET}"


def _title_row(title: str, *, double: bool = True) -> str:
    title = sanitise_text(title) or "Unknown"
    if len(title) > _TEXT_WIDTH:
        title = title[:_TEXT_WIDTH]
    v = _vbar(double)
    pad = _INNER - len(title)
    left = pad // 2
    right = pad - left
    return (
        f"{_BORDER}{v}{' ' * left}{_TITLE}{title}{_BORDER}{' ' * right}{v}{_RESET}"
    )


def _top_border(*, double: bool = True) -> str:
    if double:
        return f"{_BORDER}{_D_TL}{_D_H * _INNER}{_D_TR}{_RESET}"
    return f"{_BORDER}{_S_TL}{_S_H * _INNER}{_S_TR}{_RESET}"


def _bottom_border(*, double: bool = True) -> str:
    if double:
        return f"{_BORDER}{_D_BL}{_D_H * _INNER}{_D_BR}{_RESET}"
    return f"{_BORDER}{_S_BL}{_S_H * _INNER}{_S_BR}{_RESET}"


def _mid_border(*, double: bool = True) -> str:
    """T-junction mid rule that stays inside the box (78 horizontal cells)."""
    if double:
        return f"{_BORDER}{_D_ML}{_D_H * _INNER}{_D_MR}{_RESET}"
    return f"{_BORDER}{_S_ML}{_S_H * _INNER}{_S_MR}{_RESET}"


def _body_row(text: str, *, double: bool = False) -> str:
    """Content row; single-line sides by default (notes / series box)."""
    text = text if text is not None else ""
    if len(text) > _TEXT_WIDTH:
        text = text[:_TEXT_WIDTH]
    v = _vbar(double)
    interior_text = _pad(" " + text, _INNER)
    return f"{_BORDER}{v}{_BODY}{interior_text[0]}{interior_text[1:]}{_BORDER}{v}{_RESET}"


def _wrap_notes(notes: str) -> list[str]:
    notes = sanitise_text(notes)
    if not notes:
        return []
    lines = []
    paragraphs = notes.split("\n\n")
    for idx, para in enumerate(paragraphs):
        if para == "":
            lines.append("")
            continue
        wrapped = textwrap.wrap(
            para,
            width=_TEXT_WIDTH,
            replace_whitespace=True,
            drop_whitespace=True,
        )
        if not wrapped:
            lines.append("")
        else:
            lines.extend(wrapped)
        # Preserve blank-line paragraph separators from the Notes field.
        if idx < len(paragraphs) - 1:
            lines.append("")
    return lines


def _body_lines(notes: str) -> tuple[list[str], list[str]]:
    """Return (body_lines, warnings)."""
    warnings = []
    wrapped = _wrap_notes(notes)
    if not wrapped:
        return [], warnings
    if len(wrapped) > _MAX_BODY_LINES:
        warnings.append("body truncated to 18 lines")
        # 17 content lines + truncation marker
        kept = wrapped[: _MAX_BODY_LINES - 1]
        kept.append(_TRUNC_MARKER)
        return kept, warnings
    return wrapped, warnings


def render_readme_ans(
    *,
    title: str,
    year: str | None = None,
    genres=None,
    developer: str | None = None,
    publisher: str | None = None,
    notes: str | None = None,
    source: str | None = None,
    max_players: str | None = None,
    play_mode: str | None = None,
    series: str | None = None,
) -> tuple[bytes, list[str]]:
    """Render README.ANS bytes and a list of warning strings.

    Returns ``(cp437_msdos_ansi_bytes, warnings)``.
    """
    warnings: list[str] = []
    genres = genres or []
    if isinstance(genres, str):
        genre_str = genres
    else:
        genre_str = "; ".join(g.strip() for g in genres if g and str(g).strip())
    if not genre_str:
        genre_str = "(unclassified)"

    lines = []
    # Clear screen + home. Enable DECAWM (ESC[?7h) so the 80th column
    # auto-wraps — required for full-width MS-DOS .ANS line discipline.
    # MyMenu stock GAMEANSI files use ?7h the same way.
    prefix = f"{_ESC}?7h{_ESC}40m{_ESC}2J{_ESC}H"

    # --- Double-line box: title + metadata ------------------------------------
    lines.append(_top_border(double=True))
    lines.append(_title_row(title or "Unknown", double=True))
    lines.append(_mid_border(double=True))  # ╠════╣ under title, inside double box
    lines.append(
        _combo_info_row(
            sanitise_text(year) if year else None,
            sanitise_text(source) if source else None,
            sanitise_text(str(max_players)) if max_players not in (None, "") else None,
            sanitise_text(play_mode) if play_mode else None,
            double=True,
        )
    )
    lines.append(_field_row_simple("Genre", sanitise_text(genre_str), double=True))
    lines.append(
        _field_row_simple(
            "Developer",
            sanitise_text(developer) if developer else "n/a",
            double=True,
        )
    )
    lines.append(
        _field_row_simple(
            "Publisher",
            sanitise_text(publisher) if publisher else "n/a",
            double=True,
        )
    )
    lines.append(_bottom_border(double=True))

    # --- Single-line box: notes body + optional series ------------------------
    body, body_warns = _body_lines(notes or "")
    warnings.extend(body_warns)
    series_text = sanitise_text(series) if series else ""
    if series_text:
        label = "Series: "
        max_val = _TEXT_WIDTH - len(label)
        if len(series_text) > max_val:
            series_text = series_text[: max(0, max_val - 4)] + " ..."
        series_line = label + series_text
    else:
        series_line = ""

    if body or series_line:
        lines.append(_top_border(double=False))
        if body:
            for bl in body:
                lines.append(_body_row(bl, double=False))
        if body and series_line:
            # Inner section rule: 78 ─ between ├ ┤ (inside the single box)
            lines.append(_mid_border(double=False))
        if series_line:
            lines.append(_body_row(series_line, double=False))
        lines.append(_bottom_border(double=False))

    # Sanity: every layout row should be exactly 80 cells (box edges).
    for idx, row in enumerate(lines):
        vw = _visual_width(row)
        if vw != _COLS:
            warnings.append("row %i visual width %i (expected %i)" % (idx, vw, _COLS))

    # Clear/home prefix has zero visual width — glue onto first row so the
    # 80-cell border still triggers a single auto-wrap, not wrap+newline.
    lines[0] = prefix + lines[0]

    raw = _join_msdos_ansi_lines(lines)
    encoded = raw.encode("cp437", errors="replace")
    return encoded, warnings


def normalize_preview_style(style: str | None) -> str:
    """Normalize README preview style to ``'art'`` or ``'metadata'``."""
    val = (style or "art").strip().lower()
    if val in ("metadata", "meta", "text", "card", "info"):
        return "metadata"
    return "art"


# =============================================================================
# Authentic 1990s TheDraw / BBS Stylized ANSI Art Generator (Pure Stdlib CP437)
# =============================================================================
# Classic 2-column 80x25 composition matching DOS_Shareware_MyMenu:
#   Left  (cols 0..39):  Bold shaded CP437 block title + stylized genre/flagship motif
#   Right (cols 41..79): Framed black synopsis + iconic cobalt-blue DOS spec block

_DOS_TO_ANSI = (0, 4, 2, 6, 1, 5, 3, 7)

# Complete A-Z, 0-9 chunky 3-row TheDraw-style CP437 font (3 cols wide per glyph)
_FONT3 = {
    "A": ("▄█▄", "█▀█", "▀ ▀"), "B": ("██▄", "██▄", "██▀"), "C": ("▄██", "█  ", "▀██"),
    "D": ("██▄", "█ █", "██▀"), "E": ("███", "██ ", "███"), "F": ("███", "██ ", "█  "),
    "G": ("▄██", "█▄█", "▀██"), "H": ("█ █", "███", "█ █"), "I": ("███", " █ ", "███"),
    "J": (" ██", "  █", "██▀"), "K": ("█ █", "██ ", "█ █"), "L": ("█  ", "█  ", "███"),
    "M": ("█▄█", "█ █", "█ █"), "N": ("█▄█", "███", "█▀█"), "O": ("▄█▄", "█ █", "▀█▀"),
    "P": ("██▄", "██▀", "█  "), "Q": ("▄█▄", "█ █", "▀██"), "R": ("██▄", "██▀", "█ █"),
    "S": ("▄██", "▀█▄", "██▀"), "T": ("███", " █ ", " █ "), "U": ("█ █", "█ █", "▀█▀"),
    "V": ("█ █", "█ █", " ▀ "), "W": ("█ █", "█ █", "█▀█"), "X": ("█ █", " █ ", "█ █"),
    "Y": ("█ █", " █ ", " █ "), "Z": ("███", "▄▀ ", "███"),
    "0": ("▄█▄", "█ █", "▀█▀"), "1": ("▄█ ", " █ ", "███"), "2": ("██▄", "▄█▀", "███"),
    "3": ("██▄", " ██", "██▀"), "4": ("█ █", "███", "  █"), "5": ("███", "██▄", "██▀"),
    "6": ("▄██", "██▄", "▀█▀"), "7": ("███", " ▄▀", " █ "), "8": ("▄█▄", "███", "▀█▀"),
    "9": ("▄█▄", "▀██", "██▀"), "&": ("▄█ ", "█▄█", "▀█▄"), "-": ("   ", "███", "   "),
    ":": (" ▄ ", "   ", " ▀ "), "!": (" █ ", " █ ", " ▄ "), "+": ("   ", "▄█▄", " ▀ "),
    " ": ("  ", "  ", "  "),
}

# Chunky 5-row TheDraw-style CP437 display font for punchy short titles (<= 6 chars)
_FONT5 = {
    "A": ("▄███▄", "█▌ ▐█", "█████", "█▌ ▐█", "█▌ ▐█"),
    "B": ("████▄", "█▌ ▐█", "████▄", "█▌ ▐█", "████▀"),
    "C": ("▄████", "█▌   ", "█▌   ", "█▌   ", "▀████"),
    "D": ("████▄", "█▌ ▐█", "█▌ ▐█", "█▌ ▐█", "████▀"),
    "E": ("█████", "█▌   ", "████ ", "█▌   ", "█████"),
    "F": ("█████", "█▌   ", "████ ", "█▌   ", "█▌   "),
    "G": ("▄████", "█▌   ", "█▌ ██", "█▌ ▐█", "▀████"),
    "H": ("█▌ ▐█", "█▌ ▐█", "█████", "█▌ ▐█", "█▌ ▐█"),
    "I": ("█████", "  █▌ ", "  █▌ ", "  █▌ ", "█████"),
    "J": ("  ███", "   █▌", "   █▌", "█▌ █▌", "▀███▀"),
    "K": ("█▌ ▐█", "█▌▄█▀", "███  ", "█▌▀█▄", "█▌ ▐█"),
    "L": ("█▌   ", "█▌   ", "█▌   ", "█▌   ", "█████"),
    "M": ("█▄ ▄█", "██▀██", "█▌█▐█", "█▌ ▐█", "█▌ ▐█"),
    "N": ("██▄▐█", "█▀█▐█", "█▌▀██", "█▌ ▐█", "█▌ ▐█"),
    "O": ("▄███▄", "█▌ ▐█", "█▌ ▐█", "█▌ ▐█", "▀███▀"),
    "P": ("████▄", "█▌ ▐█", "████▀", "█▌   ", "█▌   "),
    "Q": ("▄███▄", "█▌ ▐█", "█▌█▐█", "█▌▀██", "▀███▄"),
    "R": ("████▄", "█▌ ▐█", "████▀", "█▌▀█▄", "█▌ ▐█"),
    "S": ("▄████", "█▌   ", "▀███▄", "   ▐█", "████▀"),
    "T": ("█████", "  █▌ ", "  █▌ ", "  █▌ ", "  █▌ "),
    "U": ("█▌ ▐█", "█▌ ▐█", "█▌ ▐█", "█▌ ▐█", "▀███▀"),
    "V": ("█▌ ▐█", "█▌ ▐█", "█▌ ▐█", "▀█▄█▀", "  █  "),
    "W": ("█▌ ▐█", "█▌ ▐█", "█▌█▐█", "██▄██", "▀█ █▀"),
    "X": ("█▌ ▐█", "▀█▄█▀", "  █  ", "▄█▀█▄", "█▌ ▐█"),
    "Y": ("█▌ ▐█", "▀█▄█▀", "  █▌ ", "  █▌ ", "  █▌ "),
    "Z": ("█████", "  ▄█▀", " ▄█▀ ", "▄█▀  ", "█████"),
    "0": ("▄███▄", "█▌▄▐█", "█▌█▐█", "█▌▀▐█", "▀███▀"),
    "1": (" ▄██ ", "  █▌ ", "  █▌ ", "  █▌ ", "█████"),
    "2": ("████▄", "   ▐█", "▄███▀", "█▌   ", "█████"),
    "3": ("████▄", "   ▐█", " ████", "   ▐█", "████▀"),
    "4": ("█▌ ▐█", "█▌ ▐█", "█████", "   ▐█", "   ▐█"),
    "5": ("█████", "█▌   ", "████▄", "   ▐█", "████▀"),
    "6": ("▄████", "█▌   ", "████▄", "█▌ ▐█", "▀███▀"),
    "7": ("█████", "   ▐█", "  ▄█▀", "  █▌ ", "  █▌ "),
    "8": ("▄███▄", "█▌ ▐█", "▄███▄", "█▌ ▐█", "▀███▀"),
    "9": ("▄███▄", "█▌ ▐█", "▀████", "   ▐█", "████▀"),
    " ": ("  ", "  ", "  ", "  ", "  "),
}

# Genre palettes: (row_styles_5, row_styles_3, shadow_fg, accent_fg, motif_key)
_GENRE_STYLES = {
    "fps": (
        [(14, 0, ""), (12, 4, "▓"), (4, 0, ""), (4, 0, "▒"), (8, 0, "░")],
        [(14, 0, ""), (12, 4, "▓"), (4, 0, "")],
        8, 12, "fps",
    ),
    "scifi": (
        [(15, 0, ""), (11, 0, ""), (11, 3, "▓"), (3, 1, "▒"), (9, 0, "")],
        [(15, 0, ""), (11, 3, "▓"), (9, 0, "")],
        1, 11, "scifi",
    ),
    "adventure": (
        [(13, 0, ""), (13, 5, "▓"), (5, 0, ""), (5, 1, "▓"), (1, 0, "")],
        [(15, 0, ""), (13, 5, "▓"), (5, 0, "")],
        8, 13, "adventure",
    ),
    "rpg": (
        [(14, 0, ""), (14, 6, "▓"), (6, 0, ""), (4, 0, "▒"), (8, 0, "")],
        [(15, 0, ""), (14, 6, "▓"), (6, 0, "")],
        8, 14, "rpg",
    ),
    "sim": (
        [(15, 0, ""), (11, 0, ""), (3, 1, "▓"), (9, 1, "▒"), (1, 0, "")],
        [(15, 0, ""), (11, 3, "▓"), (3, 0, "")],
        8, 11, "sim",
    ),
    "strategy": (
        [(15, 0, ""), (7, 0, ""), (7, 8, "▓"), (14, 6, "▒"), (14, 0, "")],
        [(15, 0, ""), (14, 6, "▓"), (6, 0, "")],
        8, 14, "strategy",
    ),
    "racing": (
        [(15, 0, ""), (14, 0, ""), (12, 4, "▓"), (4, 0, "▒"), (8, 0, "")],
        [(15, 0, ""), (14, 0, ""), (12, 0, "")],
        8, 14, "racing",
    ),
    "arcade": (
        [(10, 0, ""), (10, 2, "▓"), (2, 0, ""), (11, 3, "▒"), (3, 0, "")],
        [(15, 0, ""), (10, 2, "▓"), (2, 0, "")],
        8, 10, "arcade",
    ),
}

# Compact hand-crafted 90s CP437 symbolic motifs (<= 36 cols wide, <= 11 rows tall)
_MOTIFS = {
    "fps": (
        [
            "            ▄█████▄             ",
            "         ▄██▀  │  ▀██▄          ",
            "        ██▌    │    ▐██         ",
            "     ───██───  ┼  ───██───      ",
            "        ██▌    │    ▐██         ",
            "         ▀██▄  │  ▄██▀          ",
            "            ▀█████▀             ",
            "      ░░░░▒▒▒▒▓▓▓▓████▓▓▓▓      ",
        ],
        {"█": ("█", 12, 0), "▄": ("▄", 12, 0), "▀": ("▀", 12, 0), "▌": ("▌", 4, 0), "▐": ("▐", 4, 0),
         "│": ("│", 14, 0), "─": ("─", 14, 0), "┼": ("┼", 15, 0),
         "░": ("░", 4, 0), "▒": ("▒", 4, 0), "▓": ("▓", 12, 4)},
    ),
    "scifi": (
        [
            "                  ▄▄▄▄▄         ",
            "               ▄████████▄  ▄▄   ",
            "           ▄▄▄████▓▒█████▄██▀   ",
            "         ▄██▀ ████▒░█████▀      ",
            "        ▀▀     ▀████████▀       ",
            "     ▄            ▀▀▀▀▀         ",
            "   ▄████▄      ───═══>          ",
            "  ██████████>  ───═══>          ",
            "   ▀████▀                       ",
        ],
        {"█": ("█", 11, 0), "▄": ("▄", 11, 0), "▀": ("▀", 11, 0),
         "▓": ("▓", 13, 5), "▒": ("▒", 5, 1), "░": ("░", 1, 0),
         "─": ("─", 12, 0), "═": ("═", 14, 0), ">": (">", 15, 0)},
    ),
    "adventure": (
        [
            "   \\       ▄▄███████▄▄       /  ",
            "    \\\\   ▄█████████████▄   //   ",
            "     \\\\  ███▀▀ ███ ▀▀███  //    ",
            "      \\\\ ███   ███   ███ //     ",
            "       \\\\▀████▄▀█▀▄████▀//      ",
            "        XX  ▀███████▀  XX       ",
            "       //    █▀█▀█▀█    \\\\      ",
            "   ▄▄██▄▄~~~~~~~~~~~~~~~▄▄██▄▄  ",
            "  ███████▓▓▓▓▒▒▒▒▒░░░░░███████  ",
        ],
        {"█": ("█", 15, 0), "▄": ("▄", 15, 0), "▀": ("▀", 15, 0),
         "\\": ("\\", 11, 0), "/": ("/", 11, 0), "X": ("█", 14, 0),
         "~": ("~", 9, 1), "▓": ("▓", 3, 1), "▒": ("▒", 1, 0), "░": ("░", 1, 0)},
    ),
    "rpg": (
        [
            "              ▄█▄               ",
            "             ▐███▌              ",
            "             ▐█▓█▌              ",
            "      ▄▄▄▄▄▄▄▐█▓█▌▄▄▄▄▄▄▄       ",
            "     █████████████▓███████      ",
            "      ▀▀▀▀▀██▐█▓█▌██▀▀▀▀▀       ",
            "           ██▐█▓█▌██            ",
            "            ▀█████▀             ",
            "              ▀█▀               ",
        ],
        {"█": ("█", 14, 0), "▄": ("▄", 15, 0), "▀": ("▀", 6, 0),
         "▌": ("▌", 7, 0), "▐": ("▐", 7, 0), "▓": ("▓", 15, 7)},
    ),
    "sim": (
        [
            "             │                  ",
            "            ▄█▄                 ",
            "    ▄█▄     ███       ▄██▄      ",
            "    █■█   ▄█████▄     █■■█  ▄█▄ ",
            " ▄███■█   █■█■█■█ ▄██▄█■■█  █■█ ",
            " █■■█■█▄  █■█■█■█ █■■██■■█▄ █■█ ",
            " █■■█■██  █■█■█■█ █■■██■■██ █■█ ",
            " ██████████████████████████████ ",
            " ▓▓▓▓▓▓▓▓▓▓▓▓▓▓▓▓▓▓▓▓▓▓▓▓▓▓▓▓▓▓ ",
        ],
        {"│": ("│", 12, 0), "█": ("█", 3, 1), "▄": ("▄", 11, 0),
         "■": ("■", 14, 1), "▓": ("▓", 9, 1)},
    ),
    "strategy": (
        [
            "   ┌───────┬───────┬───────┐    ",
            "   │  ·  * │   ▄   │ *   · │    ",
            "   │       │  ███  │       │    ",
            "   ├───────┼──███──┼───────┤    ",
            "   │ ▄██▄  │ ▀███▀ │  ▄██▄ │    ",
            "   │ ████══╪═══┼═══╪══████ │    ",
            "   └───────┴───────┴───────┘    ",
            "      ░░░░▒▒▒▒▓▓▓▓████▓▓▓▓      ",
        ],
        {"┌": ("┌", 2, 0), "┐": ("┐", 2, 0), "└": ("└", 2, 0), "┘": ("┘", 2, 0),
         "─": ("─", 2, 0), "│": ("│", 2, 0), "┬": ("┬", 2, 0), "┴": ("┴", 2, 0),
         "├": ("├", 2, 0), "┤": ("┤", 2, 0), "┼": ("┼", 10, 0), "╪": ("╪", 10, 0),
         "═": ("═", 14, 0), "█": ("█", 10, 0), "▄": ("▄", 10, 0), "▀": ("▀", 10, 0),
         "*": ("*", 14, 0), "·": ("·", 10, 0),
         "░": ("░", 2, 0), "▒": ("▒", 2, 0), "▓": ("▓", 10, 2)},
    ),
    "racing": (
        [
            "  █ █ █ █ █ █ █ █ █ █ █ █ █ █   ",
            "   █ █ █ █ █ █ █ █ █ █ █ █ █ █  ",
            "  ════════════════════════════  ",
            "       ▄▄████████████▄▄         ",
            "    ▄████▀▀        ▀▀████▄      ",
            "   ██████  ████████  ██████     ",
            "    ▀██▀              ▀██▀      ",
            "  ════════════════════════════  ",
        ],
        {"█": ("█", 15, 0), "▄": ("▄", 12, 0), "▀": ("▀", 12, 0), "═": ("═", 14, 0)},
    ),
    "arcade": (
        [
            "      *     ▄█████▄     *       ",
            "          ▄█████████▄           ",
            "         ███▀▀███▀▀███          ",
            "        ▐███  ███  ███▌         ",
            "        ▐█████████████▌         ",
            "         ███▀█▀█▀█▀███          ",
            "          ▀█████████▀           ",
            "      ░░░░▒▒▒▒▓▓▓▓████▓▓▓▓      ",
        ],
        {"*": ("*", 14, 0), "█": ("█", 10, 0), "▄": ("▄", 10, 0), "▀": ("▀", 2, 0),
         "▌": ("▌", 2, 0), "▐": ("▐", 2, 0),
         "░": ("░", 2, 0), "▒": ("▒", 2, 0), "▓": ("▓", 10, 2)},
    ),
}


class _AnsiGrid:
    """Fixed 80x25 CP437 iCE-color cell canvas -> compact MS-DOS ANSI bytes."""

    def __init__(self, w: int = 80, h: int = 25):
        self.w = w
        self.h = h
        self.cells = [[(" ", 7, 0) for _ in range(w)] for _ in range(h)]

    def put(self, x: int, y: int, ch: str, fg: int = 7, bg: int = 0):
        if 0 <= x < self.w and 0 <= y < self.h:
            self.cells[y][x] = (ch, fg, bg)

    def rect(self, x: int, y: int, w: int, h: int, ch: str = " ", fg: int = 7, bg: int = 0):
        for j in range(h):
            for i in range(w):
                self.put(x + i, y + j, ch, fg, bg)

    def text(self, x: int, y: int, s: str, fg: int = 7, bg: int = 0):
        for i, ch in enumerate(s):
            self.put(x + i, y, ch, fg, bg)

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

    def stamp(self, ox: int, oy: int, rows: list[str], pmap: dict):
        for ry, line in enumerate(rows):
            for rx, sym in enumerate(line):
                if sym in pmap:
                    ch, fg, bg = pmap[sym]
                    self.put(ox + rx, oy + ry, ch, fg, bg)

    def draw_block_word(self, ox: int, oy: int, word: str, row_styles, shadow_fg: int, font: dict):
        x = ox
        for ch in word.upper():
            glyph = font.get(ch, font[" "])
            gw = len(glyph[0])
            if shadow_fg >= 0:
                for ry, row in enumerate(glyph):
                    for rx, px in enumerate(row):
                        if px != " ":
                            self.put(x + rx + 1, oy + ry + 1, "░", shadow_fg, 0)
            for ry, row in enumerate(glyph):
                fg, bg, ovr = row_styles[min(ry, len(row_styles) - 1)]
                for rx, px in enumerate(row):
                    if px != " ":
                        out_ch = ovr if (ovr and px == "█") else px
                        self.put(x + rx, oy + ry, out_ch, fg, bg)
            x += gw + 1

    def encode_msdos_ansi(self) -> bytes:
        prefix = f"{_ESC}?7h{_ESC}40m{_ESC}2J{_ESC}H"
        lines: list[str] = []
        cf, cb = -1, -1
        for y in range(self.h):
            parts: list[str] = []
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
                    parts.append("\x1b[" + ";".join(codes) + "m")
                    cf, cb = fg, bg
                parts.append(ch)
            row_str = "".join(parts)
            if y == 0:
                row_str = prefix + row_str
            lines.append(row_str)
        raw = _join_msdos_ansi_lines(lines) + _RESET
        return raw.encode("cp437", errors="replace")


def _pick_genre_style(genres, title: str, series: str | None = None):
    blob = " ".join([title or "", series or ""] + list(genres or [])).lower()
    if any(k in blob for k in ("shooter", "fps", "doom", "duke", "blood", "quake", "wolfenstein", "horror")):
        return _GENRE_STYLES["fps"]
    if any(k in blob for k in ("space", "sci-fi", "star ", "wing commander", "x-wing", "tie fighter", "orion", "descent", "alien")):
        return _GENRE_STYLES["scifi"]
    if any(k in blob for k in ("adventure", "monkey", "quest", "lucas", "mystery", "point")):
        return _GENRE_STYLES["adventure"]
    if any(k in blob for k in ("role", "rpg", "ultima", "wizardry", "dungeon", "elder scrolls", "might and magic")):
        return _GENRE_STYLES["rpg"]
    if any(k in blob for k in ("simcity", "construction", "management", "simulation", "tycoon")):
        return _GENRE_STYLES["sim"]
    if any(k in blob for k in ("strategy", "tactic", "war", "command", "dune", "civilization", "x-com")):
        return _GENRE_STYLES["strategy"]
    if any(k in blob for k in ("racing", "driving", "rally", "indy", "grand prix", "nfs")):
        return _GENRE_STYLES["racing"]
    return _GENRE_STYLES["arcade"]


def _word_pixel_width(word: str, font: dict) -> int:
    if not word:
        return 0
    total = 0
    for ch in word.upper():
        g = font.get(ch, font[" "])
        total += len(g[0]) + 1
    return max(0, total - 1)


def _split_display_words(title: str) -> tuple[str, str]:
    clean = re.sub(r"[^A-Za-z0-9 &:\-+!]", "", sanitise_text(title)).strip()
    words = clean.split()
    if not words:
        return ("DOS", "")
    # Drop leading "The" if multiple words so iconic title fits big
    if len(words) > 1 and words[0].lower() == "the":
        words = words[1:]
    line1 = words[0][:9]
    line2 = " ".join(words[1:])[:9] if len(words) > 1 else ""
    return (line1, line2)


def _draw_blood_flagship(g: _AnsiGrid):
    g.draw_block_word(
        5, 1, "BLOOD",
        [(12, 0, ""), (12, 4, "▓"), (4, 0, ""), (4, 0, "▒"), (4, 0, "░")],
        shadow_fg=8, font=_FONT5,
    )
    for dx, dy in ((7, 6), (13, 6), (13, 7), (22, 6), (29, 6), (29, 7)):
        g.put(dx, dy, "│" if dy == 6 else "▀", 4 if dy > 6 else 12, 0)
    hand = [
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
        "           ███▓           ",
        "           ██▒            ",
    ]
    g.stamp(7, 8, hand, {
        "█": ("█", 12, 0), "▄": ("▄", 12, 0), "▀": ("▀", 12, 0),
        "▓": ("▓", 12, 4), "▒": ("▒", 4, 0), "░": ("░", 4, 0),
    })


def render_art_readme_ans(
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
    ai_cache_dir: str | None = None,
    collection_root: str = "",
    catalog_title: str = "",
) -> tuple[bytes, list[str]]:
    """Render an authentic 1990s TheDraw (.TDF) stylized 80x25 DOS ANSI card.

    Delegates to ``ansi_studio.render_master_ansi`` (66 real bundled 1990s TheDraw
    fonts + multi-layer atmospheric backdrops + midground architecture + hero art +
    optional cached AI Master Artist bespoke overrides). Falls back cleanly if
    ``ansi_studio`` is unavailable.
    """
    try:
        import ansi_studio
        return ansi_studio.render_master_ansi(
            title=title,
            year=year,
            genres=genres,
            developer=developer,
            publisher=publisher,
            notes=notes,
            source=source,
            max_players=max_players,
            play_mode=play_mode,
            series=series,
            dosname=dosname,
            ai_cache_dir=ai_cache_dir,
            collection_root=collection_root,
            catalog_title=catalog_title,
        )
    except Exception:
        pass

    g = _AnsiGrid(80, 25)
    warnings: list[str] = []
    clean_title = sanitise_text(title) or "Unknown"
    low_title = clean_title.lower()

    row5, row3, shadow_fg, accent_fg, motif_key = _pick_genre_style(genres, clean_title, series)

    # --- Left 40 columns: Stylized 90s ANSI Artwork ---------------------------
    if low_title == "blood":
        _draw_blood_flagship(g)
    else:
        w1, w2 = _split_display_words(clean_title)
        if _word_pixel_width(w1, _FONT5) <= 36:
            ox1 = max(1, (39 - _word_pixel_width(w1, _FONT5)) // 2)
            g.draw_block_word(ox1, 1, w1, row5, shadow_fg, _FONT5)
            next_y = 7
        else:
            ox1 = max(1, (39 - _word_pixel_width(w1, _FONT3)) // 2)
            g.draw_block_word(ox1, 1, w1, row3, shadow_fg, _FONT3)
            next_y = 5

        if w2:
            if _word_pixel_width(w2, _FONT3) <= 36:
                ox2 = max(1, (39 - _word_pixel_width(w2, _FONT3)) // 2)
                g.draw_block_word(ox2, next_y, w2, row3, shadow_fg, _FONT3)
                motif_y = next_y + 4
            else:
                sub = w2.upper()[:34]
                g.text(max(1, (39 - len(sub)) // 2), next_y, sub, fg=14, bg=0)
                motif_y = next_y + 2
        else:
            motif_y = next_y + 1

        motif_rows, motif_map = _MOTIFS[motif_key]
        motif_w = max(len(r) for r in motif_rows)
        mx = max(1, (39 - motif_w) // 2)
        my = min(max(motif_y, 10), 22 - len(motif_rows))
        g.stamp(mx, my, motif_rows, motif_map)

    # Crisp bottom title/year signature under the left artwork
    footer_title = clean_title[:36]
    g.text(max(1, (39 - len(footer_title)) // 2), 22, footer_title, fg=14, bg=0)
    dev_short = sanitise_text(developer) if developer else ""
    yr_short = sanitise_text(year) if year else ""
    sub_line = "  ".join(p for p in (yr_short, dev_short[:26]) if p)[:36]
    if sub_line:
        g.text(max(1, (39 - len(sub_line)) // 2), 23, sub_line, fg=accent_fg, bg=0)

    # --- Right 39 columns (cols 41..79): Framed Synopsis + Cobalt Spec Block --
    g.box(41, 0, 39, 25, fg=15, bg=0, double=False)

    genre_str = ", ".join(g_i for g_i in (genres or []) if g_i) or "DOS"
    players_str = str(max_players) if max_players not in (None, "") else "1"
    mode_str = sanitise_text(play_mode) if play_mode else "Single Player"

    # Extract audio tags from series playlists if present
    ser_low = (series or "").lower()
    audio_tags = []
    if "mt-32" in ser_low:
        audio_tags.append("MT-32")
    if "sound canvas" in ser_low:
        audio_tags.append("SC-55")
    if "gravis ultrasound" in ser_low:
        audio_tags.append("GUS")
    audio_tags.append("SB/AdLib")

    specs = [
        ("Year", yr_short or "n/a"),
        ("Genre", sanitise_text(genre_str)),
        ("Developer", dev_short or "n/a"),
        ("Publisher", sanitise_text(publisher) if publisher else "n/a"),
        ("Players", f"{players_str} ({mode_str})"),
        ("Sound", ", ".join(audio_tags)),
    ]

    max_syn_rows = 25 - 2 - len(specs) - 1  # 16 lines available above blue spec block
    body_text = sanitise_text(notes or "")
    wrapped: list[str] = []
    for para in body_text.split("\n\n"):
        if not para.strip():
            continue
        if wrapped:
            wrapped.append("")
        wrapped.extend(textwrap.wrap(para, width=35, break_long_words=True, break_on_hyphens=False))
    if not wrapped:
        wrapped = ["No description available."]
    if len(wrapped) > max_syn_rows:
        wrapped = wrapped[:max_syn_rows]
        last = wrapped[-1]
        wrapped[-1] = (last[:32].rstrip() + "...") if len(last) > 32 else (last.rstrip() + "...")

    for i, ln in enumerate(wrapped):
        g.text(43, 1 + i, ln[:35], fg=15, bg=0)

    spec_y = 24 - len(specs)
    g.rect(42, spec_y, 37, len(specs), " ", fg=15, bg=1)
    for i, (k, v) in enumerate(specs):
        g.text(43, spec_y + i, f"{k:<9}: {v}"[:35], fg=15, bg=1)

    return g.encode_msdos_ansi(), warnings


def render_from_dosgame(
    metadata,
    *,
    source=None,
    max_players=None,
    play_mode=None,
    series=None,
    style: str = "metadata",
):
    """Convenience wrapper around a ``DosGame`` namedtuple / duck type.

    Explicit kwargs override fields present on ``metadata`` (used by tests).
    ``style='metadata'`` renders the classic A8 metadata card;
    ``style='art'`` renders the 1990s stylized ANSI art + cobalt spec layout.
    """
    renderer = render_art_readme_ans if normalize_preview_style(style) == "art" else render_readme_ans
    common = dict(
        title=getattr(metadata, "name", None) or getattr(metadata, "dosname", "Unknown"),
        year=getattr(metadata, "year", None),
        genres=getattr(metadata, "genres", None) or [],
        developer=getattr(metadata, "developer", None),
        publisher=getattr(metadata, "publisher", None),
        notes=getattr(metadata, "desc", None) or "",
        source=source if source is not None else getattr(metadata, "source", None),
        max_players=(
            max_players if max_players is not None
            else getattr(metadata, "maxplayers", None)
        ),
        play_mode=(
            play_mode if play_mode is not None
            else getattr(metadata, "playmode", None)
        ),
        series=series if series is not None else getattr(metadata, "series", None),
    )
    if renderer is render_art_readme_ans:
        common["dosname"] = getattr(metadata, "dosname", "") or ""
    return renderer(**common)


def write_readme_ans(
    game_dir: str,
    metadata,
    logger=None,
    preview_style: str = "art",
    write_secondary: bool = True,
    **kwargs,
) -> bool:
    """Write ``README.ANS`` (default preview) and ``README2.ANS`` (alternate view).

    * ``preview_style='art'``: ``README.ANS`` gets stylized 90s ANSI art + cobalt
      spec panel; ``README2.ANS`` gets the full-width structured metadata card.
    * ``preview_style='metadata'``: ``README.ANS`` gets the structured metadata
      card; ``README2.ANS`` gets the stylized 90s ANSI art panel.
    """
    try:
        primary_style = normalize_preview_style(preview_style)
        secondary_style = "metadata" if primary_style == "art" else "art"

        data, warnings = render_from_dosgame(metadata, style=primary_style, **kwargs)
        out_path = os.path.join(game_dir, "README.ANS")
        with open(out_path, "wb") as fh:
            fh.write(data)
        if logger is not None:
            for w in warnings:
                logger.log("    README.ANS: %s" % w, getattr(logger, "WARNING", None))
            logger.log("    Wrote README.ANS (%s, %i bytes)" % (primary_style, len(data)))

        if write_secondary:
            data2, _ = render_from_dosgame(metadata, style=secondary_style, **kwargs)
            out2_path = os.path.join(game_dir, "README2.ANS")
            with open(out2_path, "wb") as fh:
                fh.write(data2)
            if logger is not None:
                logger.log("    Wrote README2.ANS (%s, %i bytes)" % (secondary_style, len(data2)))
        return True
    except Exception as exc:
        if logger is not None:
            logger.log(
                "    <WARNING> README.ANS generation failed: %s" % exc,
                getattr(logger, "WARNING", None),
            )
        return False


def _resolve_platform_xml(collection_dir: str, platform: str = "auto") -> str | None:
    """Resolve LaunchBox platform XML (MS-DOS.xml or Windows 3x.xml) inside collection_dir."""
    if not collection_dir:
        return None
    plat = (platform or "auto").strip().lower()
    win3x_xml = os.path.join(collection_dir, "Data", "Platforms", "Windows 3x.xml")
    dos_xml = os.path.join(collection_dir, "Data", "Platforms", "MS-DOS.xml")
    if plat in ("win3x", "exowin3x", "windows3x", "windows 3x"):
        order = (win3x_xml, dos_xml)
    elif plat in ("dos", "exodos", "msdos", "ms-dos"):
        order = (dos_xml, win3x_xml)
    else:
        is_w3x = os.path.isdir(os.path.join(collection_dir, "eXo", "eXoWin3x")) or os.path.isdir(
            os.path.join(collection_dir, "eXo", "eXoWin3X")
        )
        order = (win3x_xml, dos_xml) if is_w3x else (dos_xml, win3x_xml)
    for cand in order:
        if os.path.isfile(cand):
            return cand
    return None


def _fast_lookup_xml_game(
    collection_dir: str, title: str, catalog_name: str = "", platform: str = "auto"
) -> dict | None:
    """Fast (~20ms) lookup of one <Game> element in MS-DOS.xml or Windows 3x.xml without parsing the full DOM."""
    xml_path = _resolve_platform_xml(collection_dir, platform=platform)
    if not xml_path:
        return None

    import xml.etree.ElementTree as ET
    from xml.sax.saxutils import escape as xml_escape

    try:
        raw = open(xml_path, "rb").read()
    except OSError:
        return None

    # Try exact <Title> match first, then strip trailing " (YYYY)" from catalog display title.
    candidates: list[str] = []
    for raw_t in (title, catalog_name):
        t = (raw_t or "").strip()
        if t and t not in candidates:
            candidates.append(t)
        stripped = re.sub(r"\s*\(\d{4}\)\s*$", "", t).strip()
        if stripped and stripped not in candidates:
            candidates.append(stripped)
        # Also try "Foo, The" -> "The Foo"
        if ", The" in stripped:
            reordered = "The " + stripped.replace(", The", "").strip()
            if reordered not in candidates:
                candidates.append(reordered)

    hit_pos = -1
    for cand in candidates:
        needle = f"<Title>{xml_escape(cand)}</Title>".encode("utf-8")
        hit_pos = raw.find(needle)
        if hit_pos != -1:
            break
    if hit_pos == -1 and catalog_name:
        # Fallback: match .bat filename inside <ApplicationPath>
        bat_needle = f"{xml_escape(catalog_name)}.bat</ApplicationPath>".encode("utf-8")
        hit_pos = raw.find(bat_needle)
    if hit_pos == -1:
        return None

    start = raw.rfind(b"<Game>", 0, hit_pos)
    end = raw.find(b"</Game>", hit_pos)
    if start == -1 or end == -1:
        return None

    try:
        elem = ET.fromstring(raw[start : end + 7])
    except ET.ParseError:
        return None

    genre_raw = elem.findtext("Genre") or ""
    genres = [g.strip() for g in genre_raw.split(";") if g.strip()]
    rel = elem.findtext("ReleaseDate") or ""
    return {
        "title": elem.findtext("Title") or title,
        "year": rel[:4] if len(rel) >= 4 else None,
        "genres": genres,
        "developer": elem.findtext("Developer") or None,
        "publisher": elem.findtext("Publisher") or None,
        "notes": elem.findtext("Notes") or "",
        "source": elem.findtext("Source") or None,
        "max_players": elem.findtext("MaxPlayers") or None,
        "play_mode": elem.findtext("PlayMode") or None,
        "series": elem.findtext("Series") or None,
    }


def _load_xml_index(collection_dir: str, platform: str = "auto") -> dict[str, dict[str, dict]]:
    """Parse MS-DOS.xml or Windows 3x.xml ONCE via streaming iterparse into O(1) lookup indices.

    Returns ``{"by_title": {...}, "by_dosname": {...}, "by_bat": {...}}``.
    Eliminates re-reading the ~40 MB XML file per game during batch AI runs.
    """
    empty: dict[str, dict[str, dict]] = {"by_title": {}, "by_dosname": {}, "by_bat": {}}
    xml_path = _resolve_platform_xml(collection_dir, platform=platform)
    if not xml_path:
        return empty

    import xml.etree.ElementTree as ET

    by_title: dict[str, dict] = {}
    by_dosname: dict[str, dict] = {}
    by_bat: dict[str, dict] = {}
    try:
        for _event, elem in ET.iterparse(xml_path, events=("end",)):
            if elem.tag != "Game":
                continue
            title_txt = (elem.findtext("Title") or "").strip()
            app_path = (elem.findtext("ApplicationPath") or "").strip()
            genre_raw = elem.findtext("Genre") or ""
            genres = [g.strip() for g in genre_raw.split(";") if g.strip()]
            rel = elem.findtext("ReleaseDate") or ""
            info = {
                "title": title_txt,
                "year": rel[:4] if len(rel) >= 4 else None,
                "genres": genres,
                "developer": elem.findtext("Developer") or None,
                "publisher": elem.findtext("Publisher") or None,
                "notes": elem.findtext("Notes") or "",
                "source": elem.findtext("Source") or None,
                "max_players": elem.findtext("MaxPlayers") or None,
                "play_mode": elem.findtext("PlayMode") or None,
                "series": elem.findtext("Series") or None,
            }
            if title_txt:
                by_title.setdefault(title_txt.lower(), info)
            if app_path:
                parts = app_path.replace("/", "\\").split("\\")
                if len(parts) >= 2:
                    by_dosname.setdefault(parts[-2].lower(), info)
                bat_stem = os.path.splitext(parts[-1])[0].strip()
                if bat_stem:
                    by_bat.setdefault(bat_stem.lower(), info)
            elem.clear()
    except Exception:
        pass
    return {"by_title": by_title, "by_dosname": by_dosname, "by_bat": by_bat}


def _lookup_xml_from_index(index: dict[str, dict[str, dict]], title: str, dosname: str = "") -> dict | None:
    """Resolve one game's XML metadata in O(1) from an index built by ``_load_xml_index``."""
    by_title = index.get("by_title") or {}
    by_dosname = index.get("by_dosname") or {}
    by_bat = index.get("by_bat") or {}

    if dosname:
        hit = by_dosname.get(dosname.strip().lower())
        if hit is not None:
            return dict(hit)

    candidates: list[str] = []
    t = (title or "").strip()
    if t:
        candidates.append(t)
        stripped = re.sub(r"\s*\(\d{4}\)\s*$", "", t).strip()
        if stripped and stripped not in candidates:
            candidates.append(stripped)
        if ", The" in stripped:
            reordered = "The " + stripped.replace(", The", "").strip()
            if reordered not in candidates:
                candidates.append(reordered)

    for cand in candidates:
        hit = by_title.get(cand.lower())
        if hit is not None:
            return dict(hit)
    if t:
        hit = by_bat.get(t.lower())
        if hit is not None:
            return dict(hit)
    return None


def _run_batch_ai(args) -> int:
    """Process a batch of games in one persistent Python process with concurrent workers.

    Parses MS-DOS.xml once, indexes box-art folders once, preloads .TDF fonts once,
    and streams one NDJSON result object per game to stdout as soon as it finishes.
    """
    import base64
    import json
    import sys
    import threading
    from concurrent.futures import ThreadPoolExecutor, as_completed
    import ansi_studio

    with open(args.batch_file, "r", encoding="utf-8") as fh:
        jobs = json.load(fh)
    if not isinstance(jobs, list):
        print("Batch file must contain a JSON array of game specs", file=sys.stderr)
        return 1

    cdir = args.ai_cache_dir or ansi_studio.default_ai_cache_dir()
    os.makedirs(cdir, exist_ok=True)

    # Parse platform XML and load TheDraw fonts ONCE for the whole batch!
    xml_index = _load_xml_index(args.collection, platform=getattr(args, "platform", "auto"))
    ansi_studio.load_tdf_fonts()

    prov = (args.ai_provider or "gemini").strip().lower()
    requested_workers = max(1, int(args.workers or 0)) if args.workers else (3 if prov in ("agy", "antigravity") else 4)
    workers = min(requested_workers, max(1, len(jobs)))

    state_lock = threading.Lock()
    print_lock = threading.Lock()
    stop_event = threading.Event()
    shared = {
        "active_model": args.ai_model or "",
        "switched_to_gemini": False,
        "quota_stopped": False,
    }

    def emit(obj: dict) -> None:
        line = json.dumps(obj)
        with print_lock:
            print(line, flush=True)

    def process_one(idx: int, item: dict) -> None:
        title = str(item.get("title") or "").strip()
        dosname = str(item.get("dosname") or "").strip()
        year = str(item.get("year") or "").strip()
        genres_raw = item.get("genres") or ""
        regenerate = bool(item.get("regenerate", False))

        if stop_event.is_set():
            emit({"event": "skipped", "index": idx, "title": title, "reason": "quota_exhausted"})
            return

        xml_info = _lookup_xml_from_index(xml_index, title, dosname)
        from_xml = xml_info is not None
        if xml_info is None:
            clean_t = re.sub(r"\s*\(\d{4}\)\s*$", "", title).strip() or title
            if isinstance(genres_raw, list):
                g_list = [str(g).strip() for g in genres_raw if str(g).strip()]
            else:
                g_list = [g.strip() for g in re.split(r"[;,]", str(genres_raw)) if g.strip()]
            xml_info = {
                "title": clean_t,
                "year": year or None,
                "genres": g_list,
                "developer": None,
                "publisher": None,
                "notes": "Mount your eXoDOS collection folder to load full game description, developer, publisher, and audio specs.",
                "source": "Commercial",
                "max_players": "1",
                "play_mode": "Single Player",
                "series": None,
            }

        slug = ansi_studio._game_slug(xml_info["title"], dosname)
        cached_file = os.path.join(cdir, f"{slug}.ans")
        if not regenerate and os.path.isfile(cached_file):
            emit({"event": "reused", "index": idx, "title": title, "resolved_title": xml_info["title"], "slug": slug})
            return

        emit({"event": "started", "index": idx, "title": title})

        for attempt in range(2):
            if stop_event.is_set():
                emit({"event": "skipped", "index": idx, "title": title, "reason": "quota_exhausted"})
                return
            with state_lock:
                mdl = shared["active_model"]
            try:
                art_bytes, bp = ansi_studio.generate_ai_ansi_art(
                    provider=args.ai_provider,
                    api_key=args.ai_api_key,
                    model=mdl,
                    endpoint=args.ai_endpoint,
                    game_info=xml_info,
                    dosname=dosname,
                    collection_root=args.collection,
                    catalog_title=title,
                    layout=args.ai_layout,
                    title_style=args.ai_title_style,
                    cache_dir=cdir,
                    concurrent_safe=(workers > 1),
                )
                meta_bytes, _ = render_readme_ans(**xml_info)
                box_art_path = ansi_studio.find_exodos_box_art(args.collection, xml_info["title"], title) or ""
                emit({
                    "event": "done",
                    "index": idx,
                    "title": title,
                    "resolved_title": xml_info["title"],
                    "slug": slug,
                    "from_xml": from_xml,
                    "is_ai_enhanced": True,
                    "ai_model_used": str((bp or {}).get("_model_used") or ""),
                    "box_art_used": bool((bp or {}).get("_box_art_used")),
                    "box_art_path": box_art_path,
                    "art_b64": base64.b64encode(art_bytes).decode("ascii"),
                    "metadata_b64": base64.b64encode(meta_bytes).decode("ascii"),
                    "art_bytes": len(art_bytes),
                })
                return
            except Exception as exc:
                msg = " ".join(str(exc).splitlines()).strip()[:280]
                low_err = msg.lower()
                is_quota = (
                    "resource_exhausted" in low_err
                    or "code 429" in low_err
                    or "http 429" in low_err
                    or "usage limit reached" in low_err
                    or "hit its usage limit" in low_err
                )
                is_third_party_quota = (
                    "third-party usage limit" in low_err
                    or "switch to gemini models" in low_err
                )
                if is_quota and is_third_party_quota and prov in ("agy", "antigravity") and attempt == 0:
                    switched_now = False
                    with state_lock:
                        if shared["active_model"] != "gemini-4-neon-high":
                            shared["active_model"] = "gemini-4-neon-high"
                            shared["switched_to_gemini"] = True
                            switched_now = True
                    if switched_now:
                        emit({"event": "model_switch", "new_model": "gemini-4-neon-high", "reason": msg})
                    continue

                if is_quota:
                    should_emit_stop = False
                    with state_lock:
                        if not shared["quota_stopped"]:
                            shared["quota_stopped"] = True
                            should_emit_stop = True
                    stop_event.set()
                    if should_emit_stop:
                        emit({"event": "quota_exhausted", "index": idx, "title": title, "error": msg})
                    else:
                        emit({"event": "skipped", "index": idx, "title": title, "reason": "quota_exhausted"})
                    return

                emit({"event": "error", "index": idx, "title": title, "error": msg})
                return

    if workers == 1:
        for idx, item in enumerate(jobs):
            process_one(idx, item)
    else:
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futs = [pool.submit(process_one, idx, item) for idx, item in enumerate(jobs)]
            for fut in as_completed(futs):
                try:
                    fut.result()
                except Exception as exc:
                    emit({"event": "error", "index": -1, "title": "", "error": str(exc)[:240]})

    return 0


def _cli_main(argv=None) -> int:
    import argparse
    import base64
    import json
    import ansi_studio

    parser = argparse.ArgumentParser(description="Render MyMenu README.ANS preview JSON")
    parser.add_argument("--title", default="", help="Game display title (e.g. 'DOOM (1993)')")
    parser.add_argument("--dosname", default="", help="Optional DOS short folder name")
    parser.add_argument("--collection", default="", help="Optional eXoDOS or eXoWin3x root for full LaunchBox XML metadata")
    parser.add_argument("--platform", default="auto", help="auto | dos | win3x")
    parser.add_argument("--year", default="", help="Fallback release year")
    parser.add_argument("--genres", default="", help="Fallback comma/semicolon-separated genres")
    parser.add_argument("--ai-enhance", action="store_true", help="Invoke AI Master ANSI Artist and cache result")
    parser.add_argument("--clear-ai-cache", action="store_true", help="Remove cached AI ANSI art for this game")
    parser.add_argument("--ai-provider", default="gemini", help="gemini | openai | agy")
    parser.add_argument("--ai-api-key", default="", help="API key for Gemini or OpenAI-compatible provider")
    parser.add_argument("--ai-model", default="", help="Model name override")
    parser.add_argument("--ai-endpoint", default="", help="OpenAI-compatible base URL (Ollama/Osaurus)")
    parser.add_argument("--ai-layout", default="full80", help="full80 | split40")
    parser.add_argument("--ai-title-style", default="thedraw", help="thedraw | integrated")
    parser.add_argument("--ai-cache-dir", default="", help="Override AI ANSI cache directory")
    parser.add_argument("--batch-file", default="", help="JSON file of batch jobs (persistent multi-worker NDJSON mode)")
    parser.add_argument("--workers", type=int, default=0, help="Concurrent AI workers for --batch-file mode")
    args = parser.parse_args(argv)

    if args.batch_file:
        return _run_batch_ai(args)
    if not args.title:
        parser.error("--title is required unless --batch-file is specified")

    xml_info = _fast_lookup_xml_game(args.collection, args.title, args.title, platform=args.platform)
    from_xml = xml_info is not None
    if xml_info is None:
        clean_t = re.sub(r"\s*\(\d{4}\)\s*$", "", args.title).strip() or args.title
        g_list = [g.strip() for g in re.split(r"[;,]", args.genres) if g.strip()]
        is_w3x = str(args.platform or "").strip().lower() in ("win3x", "exowin3x")
        xml_info = {
            "title": clean_t,
            "year": args.year or None,
            "genres": g_list,
            "developer": None,
            "publisher": None,
            "notes": (
                "Mount your eXoWin3x collection folder to load full Windows 3.1 game description, developer, publisher, and box art."
                if is_w3x
                else "Mount your eXoDOS collection folder to load full game description, developer, publisher, and audio specs."
            ),
            "source": "eXoWin3x" if is_w3x else "Commercial",
            "max_players": "1",
            "play_mode": "Single Player",
            "series": "Windows 3.1 S3 Accel" if is_w3x else None,
        }

    cdir = args.ai_cache_dir or ansi_studio.default_ai_cache_dir()
    slug = ansi_studio._game_slug(xml_info["title"], args.dosname)
    cached_file = os.path.join(cdir, f"{slug}.ans")

    if args.clear_ai_cache and os.path.isfile(cached_file):
        try:
            os.remove(cached_file)
        except OSError:
            pass

    is_ai = False
    ai_model_used = ""
    box_art_used = False
    if args.ai_enhance:
        try:
            art_bytes, bp = ansi_studio.generate_ai_ansi_art(
                provider=args.ai_provider,
                api_key=args.ai_api_key,
                model=args.ai_model,
                endpoint=args.ai_endpoint,
                game_info=xml_info,
                dosname=args.dosname,
                collection_root=args.collection,
                catalog_title=args.title,
                layout=args.ai_layout,
                title_style=args.ai_title_style,
                cache_dir=cdir,
            )
            ai_model_used = str((bp or {}).get("_model_used") or "")
            box_art_used = bool((bp or {}).get("_box_art_used"))
            is_ai = True
        except Exception as exc:
            import sys
            msg = " ".join(str(exc).splitlines()).strip()
            print(msg[:280], file=sys.stderr)
            return 1
    else:
        is_ai = os.path.isfile(cached_file)
        art_bytes, _ = render_art_readme_ans(
            dosname=args.dosname,
            ai_cache_dir=cdir,
            collection_root=args.collection,
            catalog_title=args.title,
            **xml_info,
        )

    meta_bytes, _ = render_readme_ans(**xml_info)
    box_art_path = ansi_studio.find_exodos_box_art(args.collection, xml_info["title"], args.title) or ""

    payload = {
        "title": xml_info["title"],
        "from_xml": from_xml,
        "is_ai_enhanced": is_ai,
        "ai_model_used": ai_model_used,
        "box_art_used": box_art_used,
        "box_art_path": box_art_path,
        "art_b64": base64.b64encode(art_bytes).decode("ascii"),
        "metadata_b64": base64.b64encode(meta_bytes).decode("ascii"),
        "art_bytes": len(art_bytes),
        "metadata_bytes": len(meta_bytes),
    }
    print(json.dumps(payload))
    return 0


if __name__ == "__main__":
    raise SystemExit(_cli_main())

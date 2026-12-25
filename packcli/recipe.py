"""Load pack recipes (YAML or simple game list)."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, List, Optional

from packcli.config import (
    default_audio,
    default_boot_mode,
    default_collection,
    default_dosassets,
    default_output,
    default_target,
    expand_path,
    normalize_boot_mode,
    normalize_target,
)


@dataclass
class PackRecipe:
    name: str
    games: List[str]
    collection: str = ""
    collection_type: str = "exodos"  # exodos | exowin3x
    output: str = ""
    dosassets: str = ""
    launcher: str = "mymenu"
    audio: str = "sb"  # sb | gus
    target: str = "mister"  # mister | picomem | picogus | picoide
    boot: str = "auto"  # auto | msdos622 | msdos71 | freedos | … (dosforge modes)
    prefer_gus: bool = False
    include_qemm: bool = True
    include_ultrasnd: bool = True
    include_picomem: bool = True
    pminit_gus: bool = False
    long_game_folder: bool = True
    generate_readme_ans: bool = True
    # "art" (stylized 90s ANSI art in README.ANS, full metadata in README2.ANS)
    # or "metadata" (metadata card in README.ANS, 90s art in README2.ANS).
    readme_preview_style: str = "art"
    # Boot MyMenu into Fullscreen 80x25 ANSI Showcase with 1.5s auto-hiding game list overlay.
    fullscreen_ansi: bool = False
    overlay_delay: float = 2.0
    # None keeps the historical 64 MiB save buffer. 10 means add 10% of
    # the staged game bytes on top of that.
    save_buffer_percent: Optional[int] = None
    # eXoWin3x optional streaming FAT32 VHD size (0 = auto-size standard VHD) and resume flag
    win3x_stream_vhd_mb: int = 0
    win3x_resume: bool = False
    # Output format: "vhd" (bootable VHD pack) | "direct_zip" (untouched MiSTer Direct-ZIP SD curator)
    output_format: str = "vhd"
    direct_zip_cache_gb: int = 32
    direct_zip_configure_ini: bool = True
    direct_zip_skip_existing: bool = True
    direct_zip_prune: bool = False

    def resolved(self) -> "PackRecipe":
        col_type = _normalize_collection_type(self.collection_type)
        out_fmt = _normalize_output_format(self.output_format)
        r = PackRecipe(
            name=self.name.strip() or ("Win3xPack" if col_type == "exowin3x" else "MisterPack"),
            games=list(self.games),
            collection=expand_path(self.collection or default_collection()),
            collection_type=col_type,
            output=expand_path(self.output or default_output()),
            dosassets=expand_path(self.dosassets or default_dosassets()),
            launcher=self.launcher or "mymenu",
            audio=(self.audio or "sb").lower(),
            target=normalize_target(self.target or default_target()),
            boot=normalize_boot_mode(self.boot or default_boot_mode()),
            prefer_gus=bool(self.prefer_gus),
            include_qemm=bool(self.include_qemm),
            include_ultrasnd=bool(self.include_ultrasnd),
            include_picomem=bool(self.include_picomem),
            pminit_gus=bool(self.pminit_gus),
            long_game_folder=bool(self.long_game_folder),
            generate_readme_ans=bool(self.generate_readme_ans),
            readme_preview_style=_normalize_preview_style(self.readme_preview_style),
            fullscreen_ansi=bool(self.fullscreen_ansi),
            overlay_delay=_normalize_overlay_delay(self.overlay_delay),
            save_buffer_percent=self.save_buffer_percent,
            win3x_stream_vhd_mb=max(0, int(self.win3x_stream_vhd_mb or 0)),
            win3x_resume=bool(self.win3x_resume),
            output_format=out_fmt,
            direct_zip_cache_gb=max(4, int(self.direct_zip_cache_gb or 32)),
            direct_zip_configure_ini=bool(self.direct_zip_configure_ini),
            direct_zip_skip_existing=bool(self.direct_zip_skip_existing),
            direct_zip_prune=bool(self.direct_zip_prune),
        )
        # Always stage both trees for portability across hardware.
        r.include_ultrasnd = True
        r.include_picomem = True
        if r.audio == "gus":
            r.prefer_gus = True
            r.pminit_gus = True
        # The Mac app writes "auto": one game boots into that game, more
        # than one boots MyMenu. Explicit mymenu/none is left alone.
        if (r.launcher or "").strip().lower() == "auto":
            r.launcher = "none" if len(r.games) == 1 else "mymenu"
        return r


def _as_optional_percent(val: Any) -> Optional[int]:
    if val is None or val == "":
        return None
    try:
        number = int(val)
    except (TypeError, ValueError):
        return None
    if number <= 0:
        return None
    return number


def _normalize_overlay_delay(val: Any) -> float:
    if val is None or val == "":
        return 1.5
    try:
        parsed = float(val)
    except (TypeError, ValueError):
        return 1.5
    if parsed <= 0:
        return 1.5
    return max(0.5, round(parsed, 2))


def _normalize_collection_type(val: Any) -> str:
    s = str(val or "exodos").strip().lower()
    if s in ("exowin3x", "win3x", "windows3x", "windows_3x", "windows 3x"):
        return "exowin3x"
    return "exodos"


def _normalize_output_format(val: Any) -> str:
    s = str(val or "vhd").strip().lower()
    if s in ("direct_zip", "direct-zip", "directzip", "zip", "sd_zip", "sd-zip"):
        return "direct_zip"
    return "vhd"


def _as_nonneg_int(val: Any) -> int:
    if val is None or val == "":
        return 0
    try:
        return max(0, int(val))
    except (TypeError, ValueError):
        return 0


def _normalize_preview_style(val: Any) -> str:
    s = str(val or "art").strip().lower()
    if s in ("metadata", "meta", "text", "card", "info"):
        return "metadata"
    return "art"


def _as_bool(val: Any, default: bool = False) -> bool:
    if val is None:
        return default
    if isinstance(val, bool):
        return val
    return str(val).strip().lower() in ("1", "true", "yes", "on")


def load_recipe(path: str | Path) -> PackRecipe:
    path = Path(path)
    text = path.read_text(encoding="utf-8")
    data: dict
    if path.suffix.lower() in (".yaml", ".yml"):
        try:
            import yaml
        except ImportError as exc:
            raise SystemExit(
                "PyYAML required for .yaml recipes: pip install pyyaml"
            ) from exc
        data = yaml.safe_load(text) or {}
    else:
        # Plain selection: one game title per line; name from filename
        games = [ln.strip() for ln in text.splitlines() if ln.strip() and not ln.startswith("#")]
        data = {"name": path.stem, "games": games}

    if not isinstance(data, dict):
        raise SystemExit("recipe must be a mapping")

    opts = data.get("options") or {}
    if not isinstance(opts, dict):
        opts = {}

    games = data.get("games") or []
    if isinstance(games, str):
        games = [games]
    games = [str(g).strip() for g in games if str(g).strip()]

    return PackRecipe(
        name=str(data.get("name") or path.stem),
        games=games,
        collection=str(data.get("collection") or ""),
        collection_type=_normalize_collection_type(
            data.get("collection_type") or opts.get("collection_type") or "exodos"
        ),
        output=str(data.get("output") or ""),
        dosassets=str(data.get("dosassets") or opts.get("dosassets") or ""),
        launcher=str(opts.get("launcher") or data.get("launcher") or "mymenu"),
        audio=str(opts.get("audio") or data.get("audio") or default_audio() or "sb"),
        target=str(
            opts.get("target") or data.get("target") or default_target() or "mister"
        ),
        boot=str(
            opts.get("dos")
            or opts.get("boot")
            or data.get("dos")
            or data.get("boot")
            or default_boot_mode()
            or "auto"
        ),
        prefer_gus=_as_bool(opts.get("prefer_gus") or data.get("prefer_gus")),
        include_qemm=_as_bool(opts.get("include_qemm"), True),
        include_ultrasnd=_as_bool(opts.get("include_ultrasnd"), True),
        include_picomem=_as_bool(opts.get("include_picomem"), True),
        pminit_gus=_as_bool(opts.get("pminit_gus")),
        long_game_folder=_as_bool(opts.get("long_game_folder"), True),
        generate_readme_ans=_as_bool(opts.get("generate_readme_ans"), True),
        readme_preview_style=_normalize_preview_style(
            opts.get("readme_preview_style", data.get("readme_preview_style", "art"))
        ),
        fullscreen_ansi=_as_bool(
            opts.get("fullscreen_ansi", data.get("fullscreen_ansi")), False
        ),
        overlay_delay=_normalize_overlay_delay(
            opts.get("overlay_delay", data.get("overlay_delay", 2.0))
        ),
        save_buffer_percent=_as_optional_percent(
            opts.get("save_buffer_percent", data.get("save_buffer_percent"))
        ),
        win3x_stream_vhd_mb=_as_nonneg_int(
            opts.get("win3x_stream_vhd_mb", data.get("win3x_stream_vhd_mb", 0))
        ),
        win3x_resume=_as_bool(
            opts.get("win3x_resume", data.get("win3x_resume")), False
        ),
        output_format=_normalize_output_format(
            opts.get("output_format", data.get("output_format", "vhd"))
        ),
        direct_zip_cache_gb=_as_nonneg_int(
            opts.get("direct_zip_cache_gb", data.get("direct_zip_cache_gb", 32))
        )
        or 32,
        direct_zip_configure_ini=_as_bool(
            opts.get("direct_zip_configure_ini", data.get("direct_zip_configure_ini")),
            True,
        ),
        direct_zip_skip_existing=_as_bool(
            opts.get("direct_zip_skip_existing", data.get("direct_zip_skip_existing")),
            True,
        ),
        direct_zip_prune=_as_bool(
            opts.get("direct_zip_prune", data.get("direct_zip_prune")),
            False,
        ),
    ).resolved()

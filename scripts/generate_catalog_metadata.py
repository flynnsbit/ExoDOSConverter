#!/usr/bin/env python3
"""Generate data/eXoDOSv6_metadata.tsv (dosname, genres, has_cd, year) from eXoDOS."""

from __future__ import annotations

import csv
import os
import sys
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path


def generate(collection_dir: Path, converter_dir: Path) -> int:
    csv_path = converter_dir / "data" / "eXoDOSv6.csv"
    out_path = converter_dir / "data" / "eXoDOSv6_metadata.tsv"
    xml_path = collection_dir / "Data" / "Platforms" / "MS-DOS.xml"
    meta_zip = collection_dir / "Content" / "!DOSmetadata.zip"
    overrides_csv = converter_dir / "data" / "mister" / "overrides.csv"

    csv_entries: dict[str, tuple[str, str]] = {}
    with csv_path.open("r", encoding="utf-8") as fh:
        for line in fh:
            raw = line.strip()
            if not raw or raw.startswith("#") or ";" not in raw:
                continue
            title, dosname = raw.split(";", 1)
            d = dosname.strip()
            csv_entries[d.lower()] = (title.strip(), d)

    xml_genres: dict[str, list[str]] = {}
    xml_years: dict[str, str] = {}
    if xml_path.is_file():
        tree = ET.parse(xml_path)
        for game in tree.findall(".//Game"):
            app = game.findtext("ApplicationPath") or ""
            parts = app.replace("/", "\\").split("\\")
            if len(parts) < 2:
                continue
            key = parts[-2].strip().lower()
            raw_g = game.findtext("Genre") or ""
            genres: list[str] = []
            for part in raw_g.split(";"):
                p = part.strip()
                if not p:
                    continue
                top = p.split(" / ", 1)[0].strip()
                if top and top not in genres:
                    genres.append(top)
            if genres:
                xml_genres[key] = genres
            rd = (game.findtext("ReleaseDate") or "").strip()
            if len(rd) >= 4 and rd[:4].isdigit():
                xml_years[key] = rd[:4]

    cd_set: set[str] = set()
    if meta_zip.is_file():
        with zipfile.ZipFile(meta_zip, "r") as zf:
            for info in zf.infolist():
                low = info.filename.lower().replace("\\", "/")
                if low.endswith("/dosbox.conf"):
                    dosname_key = low.split("/")[-2]
                    data = zf.read(info).lower()
                    if (
                        b"-t cdrom" in data
                        or b"-t iso" in data
                        or b"\\cd\\" in data
                        or b"/cd/" in data
                    ):
                        cd_set.add(dosname_key)

    if overrides_csv.is_file():
        with overrides_csv.open("r", encoding="utf-8", newline="") as fh:
            reader = csv.DictReader(
                r for r in fh if r.strip() and not r.lstrip().startswith("#")
            )
            for row in reader:
                otype = (row.get("override_type") or "").strip().lower()
                if otype in ("unused_cd", "mount_other_game_cd", "run_bat_handling"):
                    cd_set.add((row.get("dosname") or "").strip().lower())

    for key, (title, _) in csv_entries.items():
        tl = title.lower()
        if "(cd-rom)" in tl or "(cd)" in tl:
            cd_set.add(key)

    rows = []
    for key in sorted(csv_entries.keys()):
        _, dosname = csv_entries[key]
        genres = xml_genres.get(key) or xml_genres.get(key + ".") or []
        has_cd = "1" if key in cd_set else "0"
        year = xml_years.get(key) or ""
        rows.append(f"{dosname}\t{'|'.join(genres)}\t{has_cd}\t{year}\n")

    with out_path.open("w", encoding="utf-8", newline="\n") as fh:
        fh.write("dosname\tgenres\thas_cd\tyear\n")
        fh.writelines(rows)

    print(
        f"Wrote {len(rows)} rows to {out_path} "
        f"(genres={sum(1 for k in csv_entries if k in xml_genres)}, cd={sum(1 for k in csv_entries if k in cd_set)})"
    )
    return 0


if __name__ == "__main__":
    col = Path(sys.argv[1] if len(sys.argv) > 1 else "/Volumes/exodos/eXoDOS")
    conv = Path(__file__).resolve().parents[1]
    raise SystemExit(generate(col, conv))

#!/usr/bin/env python3
"""Generate data/eXoDOSv6_metadata.tsv (dosname, genres, has_cd, year, favorite, community_rank, rating, top300_pack, playlists) from eXoDOS."""

from __future__ import annotations

import csv
import os
import sys
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path


def _norm_title(s: str) -> str:
    return " ".join(s.strip().lower().split())


def generate(collection_dir: Path, converter_dir: Path, top300_path: Path | None = None) -> int:
    csv_path = converter_dir / "data" / "eXoDOSv6.csv"
    out_path = converter_dir / "data" / "eXoDOSv6_metadata.tsv"
    xml_path = collection_dir / "Data" / "Platforms" / "MS-DOS.xml"
    playlists_dir = collection_dir / "Data" / "Playlists"
    meta_zip = collection_dir / "Content" / "!DOSmetadata.zip"
    overrides_csv = converter_dir / "data" / "mister" / "overrides.csv"

    csv_entries: dict[str, tuple[str, str]] = {}
    title_to_key: dict[str, str] = {}
    with csv_path.open("r", encoding="utf-8") as fh:
        for line in fh:
            raw = line.strip()
            if not raw or raw.startswith("#") or ";" not in raw:
                continue
            title, dosname = raw.split(";", 1)
            t = title.strip()
            d = dosname.strip()
            k = d.lower()
            csv_entries[k] = (t, d)
            title_to_key[_norm_title(t)] = k

    # Load curated Top 300 packlist (e.g. exodos-toolkit/baseline/packlists/Top300Games-v6.lst)
    top300_keys: set[str] = set()
    if top300_path and top300_path.is_file():
        with top300_path.open("r", encoding="utf-8") as fh:
            for line in fh:
                nt = _norm_title(line)
                if not nt or nt.startswith("#"):
                    continue
                k = title_to_key.get(nt)
                if k:
                    top300_keys.add(k)

    # Load explicit LaunchBox playlist GameIds (Quality Freeware)
    freeware_ids: set[str] = set()
    qf_xml = playlists_dir / "Quality Freeware.xml"
    if qf_xml.is_file():
        try:
            qtree = ET.parse(qf_xml)
            for pg in qtree.findall(".//PlaylistGame"):
                gid = (pg.findtext("GameId") or "").strip().lower()
                if gid:
                    freeware_ids.add(gid)
        except ET.ParseError:
            pass

    xml_genres: dict[str, list[str]] = {}
    xml_years: dict[str, str] = {}
    xml_favorites: set[str] = set()
    xml_rating_raw: dict[str, tuple[float, int]] = {}
    xml_playlists: dict[str, list[str]] = {}

    if xml_path.is_file():
        tree = ET.parse(xml_path)
        for game in tree.findall(".//Game"):
            app = game.findtext("ApplicationPath") or ""
            parts = app.replace("/", "\\").split("\\")
            if len(parts) < 2:
                continue
            key = parts[-2].strip().lower()
            if key not in csv_entries and key.endswith(".") and key[:-1] in csv_entries:
                key = key[:-1]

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

            if (game.findtext("Favorite") or "").strip().lower() == "true":
                xml_favorites.add(key)

            try:
                sr = float(game.findtext("CommunityStarRating") or 0.0)
                votes = int(game.findtext("CommunityStarRatingTotalVotes") or 0)
            except ValueError:
                sr, votes = 0.0, 0
            if sr > 0.0 and votes > 0:
                prev = xml_rating_raw.get(key)
                if prev is None or votes > prev[1]:
                    xml_rating_raw[key] = (sr, votes)

            series_low = (game.findtext("Series") or "").lower()
            gid = (game.findtext("ID") or "").strip().lower()
            tags: list[str] = []
            if "mt-32" in series_low:
                tags.append("mt32")
            if "sound canvas" in series_low:
                tags.append("sc55")
            if "gravis ultrasound" in series_low:
                tags.append("gus")
            if "3dfx" in series_low:
                tags.append("3dfx")
            if gid and gid in freeware_ids:
                tags.append("freeware")
            if tags:
                xml_playlists[key] = tags

    # Compute Bayesian community rank (prior m=25, C=3.2) across catalog games with votes
    scored: list[tuple[float, int, float, str]] = []
    for k, (sr, votes) in xml_rating_raw.items():
        if k not in csv_entries:
            continue
        bayes = (votes * sr + 25.0 * 3.2) / (votes + 25.0)
        scored.append((bayes, votes, sr, k))
    scored.sort(key=lambda item: (item[0], item[1], item[2]), reverse=True)
    community_rank: dict[str, int] = {k: idx for idx, (_, _, _, k) in enumerate(scored, 1)}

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
        fav = "1" if key in xml_favorites else "0"
        rank = str(community_rank[key]) if key in community_rank else ""
        rating = f"{xml_rating_raw[key][0]:.1f}" if key in xml_rating_raw else ""
        t300 = "1" if key in top300_keys else "0"
        pl = "|".join(xml_playlists.get(key) or [])
        rows.append(f"{dosname}\t{'|'.join(genres)}\t{has_cd}\t{year}\t{fav}\t{rank}\t{rating}\t{t300}\t{pl}\n")

    with out_path.open("w", encoding="utf-8", newline="\n") as fh:
        fh.write("dosname\tgenres\thas_cd\tyear\tfavorite\tcommunity_rank\trating\ttop300_pack\tplaylists\n")
        fh.writelines(rows)

    print(
        f"Wrote {len(rows)} rows to {out_path} "
        f"(genres={sum(1 for k in csv_entries if k in xml_genres)}, "
        f"cd={sum(1 for k in csv_entries if k in cd_set)}, "
        f"fav={sum(1 for k in csv_entries if k in xml_favorites)}, "
        f"ranked={len(community_rank)}, "
        f"top300_pack={len(top300_keys)}, "
        f"playlists={sum(1 for k in csv_entries if k in xml_playlists)})"
    )
    return 0


if __name__ == "__main__":
    col = Path(sys.argv[1] if len(sys.argv) > 1 else "/Volumes/exodos/eXoDOS")
    conv = Path(__file__).resolve().parents[1]
    default_t300 = conv.parent / "exodos-toolkit" / "baseline" / "packlists" / "Top300Games-v6.lst"
    t300 = Path(sys.argv[2]) if len(sys.argv) > 2 else (default_t300 if default_t300.is_file() else None)
    raise SystemExit(generate(col, conv, t300))

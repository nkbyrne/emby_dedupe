#!/usr/bin/env python3

import argparse
import os
import re
import shutil
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import requests

# ---------- Scoring tables ----------

RES_WEIGHTS = {
    4320: 520,
    2160: 420,
    1440: 340,
    1080: 280,
    720: 200,
    576: 160,
    480: 140,
}
CODEC_WEIGHTS = {
    "av1": 120,
    "hevc": 110,
    "h265": 110,
    "x265": 110,
    "h264": 80,
    "x264": 80,
    "vc1": 50,
    "mpeg2video": 30,
    "xvid": 20,
    "divx": 20,
}
SOURCE_HINT_WEIGHTS = {
    "remux": 130,
    "bluray": 110,
    "blu.ray": 110,
    "bdrip": 95,
    "brrip": 90,
    "web.dl": 85,
    "webdl": 85,
    "webrip": 75,
    "hdtv": 60,
    "dvdrip": 40,
    "imax": 20,          # helps fullscreen if height is not reported
    "open.matte": 30,    # filename hint for taller AR
    "openmatte": 30,
}
AUDIO_HINT_WEIGHTS = {
    "atmos": 90,     # still detected as Dolby family, see prefer-dolby logic below
    "truehd": 80,    # Dolby
    "dtshd": 70,     # DTS-HD
    "dts.hd": 70,
    "dts": 60,
    "ddp": 50,       # Dolby Digital Plus
    "eac3": 50,      # same as DDP
    "flac": 45,
    "pcm": 45,
    "7.1": 40,
    "5.1": 30,
    "aac": 25,
    "ac3": 25,       # Dolby Digital
    "mp3": 10,
}
HDR_HINT_WEIGHTS = {
    "dolby.vision": 90,
    "dv": 90,
    "hdr10plus": 80,
    "hdr10+": 80,
    "hdr10": 70,
    "hdr": 60,
}

# filename normalizers so hints match
FILENAME_NORMALIZERS = [
    (r"\bvc[-_. ]?1\b", "vc1"),
    (r"\bdts[-_. ]?hd(?:[-_. ]?ma)?\b", "dtshd"),
    (r"\bblu[-_. ]?ray\b", "blu.ray"),
    (r"\bweb[-_. ]?dl\b", "web.dl"),
    (r"\bopen[-_. ]?matte\b", "open.matte"),
]

VIDEO_EXTS = {".mkv", ".mp4", ".m4v", ".avi", ".mov", ".ts", ".m2ts", ".webm", ".mpg", ".mpeg", ".wmv"}


@dataclass
class VersionCandidate:
    group_key: str
    title: str
    year: Optional[int]
    item_id: str
    path: Optional[str]
    size_bytes: Optional[int]
    height: Optional[int]
    width: Optional[int]
    video_codec: Optional[str]
    audio_layout: Optional[str]
    audio_codecs: List[str] = field(default_factory=list)
    hdr_hint: Optional[str] = None
    source_hints: List[str] = field(default_factory=list)
    score: int = 0

    def pretty(self) -> str:
        size = format_size(self.size_bytes) if self.size_bytes else "N/A"
        res = f"{self.width}x{self.height}" if self.width and self.height else "N/A"
        vcodec = self.video_codec or "unknown"
        audio = ",".join(self.audio_codecs) or "-"
        hdr = self.hdr_hint or "-"
        return f"{size:>9}  {res:>11}  {vcodec:10}  {audio:14}  {hdr:10}  {self.path or '(no path)'}"


def normalize_name(s: str) -> str:
    s = s.lower()
    for pat, repl in FILENAME_NORMALIZERS:
        s = re.sub(pat, repl, s)
    return s


def detect_hints_from_path(path: Optional[str]) -> Tuple[List[str], List[str], Optional[str]]:
    if not path:
        return [], [], None
    s = normalize_name(Path(path).name)
    src = []
    aud = []
    hdr = None
    for k in SOURCE_HINT_WEIGHTS:
        if re.search(rf"\b{re.escape(k)}\b", s):
            src.append(k)
    for k in AUDIO_HINT_WEIGHTS:
        if re.search(rf"\b{re.escape(k)}\b", s):
            aud.append(k)
    for k in ["dolby.vision", "dv", "hdr10plus", "hdr10+", "hdr10", "hdr"]:
        if re.search(rf"\b{re.escape(k)}\b", s):
            hdr = k
            break
    return src, aud, hdr


def is_dolby_codec(name: str) -> bool:
    n = name.lower()
    return any(tag in n for tag in ["ac3", "eac3", "ddp", "dolby", "truehd", "atmos"])


def size_points(nbytes: Optional[int]) -> int:
    if not nbytes:
        return 0
    return int((nbytes / (1024 ** 3)) * 5)


def score_candidate(v: VersionCandidate, prefer_4k: bool, prefer_dolby_51: bool, prefer_fullscreen: bool) -> int:
    score = 0

    # resolution
    if v.height:
        h = v.height
        if 2000 <= h < 3000:
            h = 2160
        elif 1000 <= h < 2000:
            h = 1080
        elif 700 <= h < 1000:
            h = 720
        score += RES_WEIGHTS.get(h, 0)

    # codec
    if v.video_codec:
        score += CODEC_WEIGHTS.get(v.video_codec.lower(), 0)

    # HDR
    if v.hdr_hint:
        score += HDR_HINT_WEIGHTS.get(v.hdr_hint.lower(), 0)

    # audio generic scoring
    for a in v.audio_codecs:
        score += AUDIO_HINT_WEIGHTS.get(a.lower(), 0)
    if v.audio_layout:
        if re.search(r"\b7\.1\b", v.audio_layout):
            score += 40
        elif re.search(r"\b5\.1\b", v.audio_layout):
            score += 30

    # source hints from filename
    for s in v.source_hints:
        score += SOURCE_HINT_WEIGHTS.get(s.lower(), 0)

    # preference: 4k
    if prefer_4k and v.height and v.height >= 2000:
        score += 60

    # preference: Dolby 5.1
    if prefer_dolby_51:
        has_51 = bool(v.audio_layout and re.search(r"\b5\.1\b", v.audio_layout))
        has_dolby = any(is_dolby_codec(a) for a in (v.audio_codecs or []))
        # strong bonus when both are true
        if has_51 and has_dolby:
            score += 120
        # soft bonus for Dolby with any layout
        elif has_dolby:
            score += 60
        # small bonus for 5.1 even if not Dolby
        elif has_51:
            score += 30
        # soft penalty if clearly DTS but not Dolby
        if any("dts" in a for a in (v.audio_codecs or [])) and not has_dolby:
            score -= 30

    # preference: fullscreen on 16:9
    if prefer_fullscreen:
        # prefer aspect ratios near 1.78, based on actual stream if possible
        if v.width and v.height and v.height > 0:
            ar = float(v.width) / float(v.height)
            # distance from 1.777..., clamp bonus
            diff = abs(ar - (16.0 / 9.0))
            if diff <= 0.02:
                score += 90        # essentially fills the screen
            elif diff <= 0.08:
                score += 50
            elif diff <= 0.15:
                score += 20
            # else no bonus
        # filename hints if no dimensions
        if any(h in v.source_hints for h in ["open.matte", "imax"]):
            score += 25

    # size as tiebreaker
    score += size_points(v.size_bytes)
    return score


def format_size(n: Optional[int]) -> str:
    if n is None:
        return "N/A"
    f = float(n)
    for unit in ["B", "KB", "MB", "GB", "TB", "PB"]:
        if f < 1024.0:
            return f"{f:3.1f}{unit}"
        f /= 1024.0
    return f"{f:3.1f}EB"


class EmbyClient:
    def __init__(self, base_url: str, api_key: str, timeout: int = 20):
        self.base = base_url.rstrip("/")
        self.session = requests.Session()
        self.session.headers.update({"X-Emby-Token": api_key})
        self.timeout = timeout

    def get(self, path: str, params: Dict = None) -> Dict:
        url = f"{self.base}{path}"
        r = self.session.get(url, params=params or {}, timeout=self.timeout)
        r.raise_for_status()
        return r.json()

    def iter_movies(self, library_id: Optional[str] = None, page_size: int = 200):
        start = 0
        while True:
            params = {
                "IncludeItemTypes": "Movie",
                "Recursive": "true",
                "StartIndex": str(start),
                "Limit": str(page_size),
                "Fields": "Path,MediaSources,MediaStreams,ProductionYear,ProviderIds,SortName,Name,CommunityRating,CriticRating",
            }
            if library_id:
                params["ParentId"] = library_id
            data = self.get("/Items", params=params)
            items = data.get("Items", [])
            if not items:
                break
            for it in items:
                yield it
            start += len(items)
            total = data.get("TotalRecordCount", 0)
            if start >= total:
                break


def provider_group_key(item: Dict) -> Optional[str]:
    pids = item.get("ProviderIds") or {}
    for key in ("Tmdb", "Imdb", "TmdbId", "ImdbId"):
        val = pids.get(key) or item.get(key)
        if val:
            k = key.lower().replace("id", "")
            return f"{k}:{val}"
    return None


def fallback_title_year_key(item: Dict) -> Optional[str]:
    year = item.get("ProductionYear")
    name = item.get("SortName") or item.get("Name")
    if not name:
        path = item.get("Path")
        if path:
            m = re.search(r"([^/\\]+)\s*\((19|20)\d{2}\)", Path(path).parent.name)
            if m:
                name = m.group(1)
                year = int(m.group(2))
    if not name:
        return None
    base = re.sub(r"[^a-z0-9]+", ".", name.lower()).strip(".")
    return f"title:{base}.{year}" if year else f"title:{base}"


def detect_hints_from_path_full(path: Optional[str]) -> Tuple[List[str], List[str], Optional[str]]:
    # wrapper that also collects source hints like open matte
    return detect_hints_from_path(path)


def extract_candidates_from_item(item: Dict, base_path: Optional[Path], min_bytes: int) -> List[VersionCandidate]:
    gid = provider_group_key(item) or fallback_title_year_key(item)
    if not gid:
        return []
    title = item.get("Name") or ""
    year = item.get("ProductionYear")
    base_item_path = item.get("Path")
    cands: List[VersionCandidate] = []

    sources = item.get("MediaSources") or []
    if sources:
        for ms in sources:
            v = VersionCandidate(
                group_key=gid,
                title=title,
                year=year,
                item_id=item.get("Id"),
                path=ms.get("Path") or base_item_path,
                size_bytes=ms.get("Size"),
                height=None,
                width=None,
                video_codec=None,
                audio_layout=None,
                audio_codecs=[],
            )
            for st in ms.get("MediaStreams") or []:
                t = st.get("Type")
                if t == "Video":
                    v.width = v.width or st.get("Width")
                    v.height = v.height or st.get("Height")
                    vc = st.get("Codec")
                    if vc:
                        v.video_codec = str(vc).lower()
                    for k in ("VideoRange", "VideoRangeType", "VideoDynamicRange", "ColorPrimaries"):
                        val = st.get(k)
                        if val:
                            vv = str(val).lower()
                            if "dolby" in vv:
                                v.hdr_hint = "dolby.vision"
                            elif "hdr10+" in vv or "hdr10plus" in vv:
                                v.hdr_hint = "hdr10plus"
                            elif "hdr10" in vv or "hdr" in vv:
                                v.hdr_hint = "hdr10" if "10" in vv else "hdr"
                elif t == "Audio":
                    ch = st.get("ChannelLayout") or st.get("Channels")
                    if ch:
                        v.audio_layout = str(ch).lower()
                    ac = st.get("Codec")
                    if ac:
                        v.audio_codecs.append(str(ac).lower())
            src_h, aud_h, hdr_h = detect_hints_from_path_full(v.path)
            v.source_hints = src_h
            for a in aud_h:
                if a not in v.audio_codecs:
                    v.audio_codecs.append(a)
            if not v.hdr_hint and hdr_h:
                v.hdr_hint = hdr_h

            if not v.path:
                continue
            p = Path(v.path)
            if base_path:
                try:
                    p.resolve().relative_to(base_path)
                except Exception:
                    continue
            if p.suffix.lower() not in VIDEO_EXTS:
                continue
            try:
                st = p.stat()
                v.size_bytes = v.size_bytes or st.st_size
                if v.size_bytes < min_bytes:
                    continue
            except Exception:
                pass
            cands.append(v)
    else:
        if base_item_path:
            p = Path(base_item_path)
            if base_path:
                try:
                    p.resolve().relative_to(base_path)
                except Exception:
                    return []
            if p.suffix.lower() in VIDEO_EXTS:
                src_h, aud_h, hdr_h = detect_hints_from_path_full(base_item_path)
                v = VersionCandidate(
                    group_key=gid,
                    title=title,
                    year=year,
                    item_id=item.get("Id"),
                    path=base_item_path,
                    size_bytes=None,
                    height=None,
                    width=None,
                    video_codec=None,
                    audio_layout=None,
                    audio_codecs=list(aud_h),
                    hdr_hint=hdr_h,
                    source_hints=src_h,
                )
                try:
                    st = p.stat()
                    v.size_bytes = st.st_size
                    if v.size_bytes >= min_bytes:
                        cands.append(v)
                except Exception:
                    cands.append(v)
    return cands


def safe_remove(path: Path, trash_dir: Optional[Path], hard_delete: bool) -> Tuple[bool, str]:
    try:
        if trash_dir:
            trash_dir.mkdir(parents=True, exist_ok=True)
            target = trash_dir / path.name
            idx = 1
            while target.exists():
                target = trash_dir / f"{target.stem}.{idx}{target.suffix}"
                idx += 1
            shutil.move(str(path), str(target))
            return True, f"moved to {target}"
        if hard_delete:
            path.unlink()
            return True, "deleted"
        path.unlink()
        return True, "deleted"
    except Exception as e:
        return False, str(e)


# ---------- IMDb rating helpers ----------

def imdb_id_from_item(item: Dict) -> Optional[str]:
    pids = item.get("ProviderIds") or {}
    imdb = pids.get("Imdb") or pids.get("ImdbId")
    if imdb:
        imdb = str(imdb)
        if not imdb.startswith("tt"):
            imdb = f"tt{imdb}"
        return imdb
    return None


def imdb_rating_via_omdb(imdb_id: str, api_key: str) -> Optional[float]:
    try:
        r = requests.get("http://www.omdbapi.com/", params={"i": imdb_id, "apikey": api_key}, timeout=15)
        r.raise_for_status()
        data = r.json()
        val = data.get("imdbRating")
        if val and val != "N/A":
            return float(val)
    except Exception:
        return None
    return None


def get_movie_rating(item: Dict, omdb_api_key: Optional[str]) -> Tuple[Optional[float], str]:
    """
    Returns (rating, source), where source is 'imdb', 'community', or 'none'.
    """
    if omdb_api_key:
        imdb_id = imdb_id_from_item(item)
        if imdb_id:
            r = imdb_rating_via_omdb(imdb_id, omdb_api_key)
            if r is not None:
                return r, "imdb"
    # fallback to Emby community rating
    cr = item.get("CommunityRating")
    if isinstance(cr, (int, float)):
        try:
            return float(cr), "community"
        except Exception:
            pass
    return None, "none"


def collect_all_paths_for_item(item: Dict, base_path: Optional[Path], min_bytes: int) -> List[Path]:
    paths = []
    cands = extract_candidates_from_item(item, base_path=base_path, min_bytes=min_bytes)
    for v in cands:
        if v.path:
            p = Path(v.path)
            if p.suffix.lower() in VIDEO_EXTS:
                paths.append(p)
    return paths


def main():
    ap = argparse.ArgumentParser(description="Delete lower quality duplicate movies using Emby metadata, and optionally cull low-rated titles")
    ap.add_argument("--emby-url", required=True, help="Base URL, for example http://pc.lan:8096")
    ap.add_argument("--api-key", required=True, help="Emby API key")
    ap.add_argument("--library-id", help="Optional library ParentId to limit the scan")
    ap.add_argument("--base-path", help="Only act on files under this path, safety net")
    ap.add_argument("--min-size-mb", type=int, default=100, help="Ignore files smaller than this size")
    ap.add_argument("--prefer-4k", action="store_true", help="Prefer 2160p even if smaller")
    ap.add_argument("--prefer-dolby-51", action="store_true", help="Prefer Dolby codecs and 5.1 layout")
    ap.add_argument("--prefer-fullscreen", action="store_true", help="Prefer versions close to 16:9 aspect ratio")
    ap.add_argument("--delete", action="store_true", help="Perform deletions or moves, default is dry run")
    ap.add_argument("--trash-dir", help="If set, move losers here instead of unlinking")
    ap.add_argument("--hard-delete", action="store_true", help="Unlink losers instead of moving to trash")

    # New options for IMDb culling
    ap.add_argument("--min-imdb", type=float, help="Delete any movie with IMDb rating strictly below this value")
    ap.add_argument("--omdb-api-key", help="OMDb API key, defaults to env OMDB_API_KEY", default=os.environ.get("OMDB_API_KEY"))

    ap.add_argument("--debug-groups", action="store_true", help="Print group keys and members that were found")
    args = ap.parse_args()

    client = EmbyClient(args.emby_url, args.api_key)
    base_path = Path(args.base_path).resolve() if args.base_path else None
    trash_dir = Path(args.trash_dir).resolve() if args.trash_dir else None
    min_bytes = args.min_size_mb * 1024 * 1024

    groups: Dict[str, List[VersionCandidate]] = {}
    total_items = 0

    # Stats for low rated cull
    low_rated_movies = 0
    low_rated_files_removed = 0
    low_rated_planned: List[str] = []

    # First pass, iterate items and optionally cull low rated titles
    for item in client.iter_movies(library_id=args.library_id):
        total_items += 1

        # Low rated pass
        if args.min_imdb is not None:
            rating, rsrc = get_movie_rating(item, args.omdb_api_key)
            title = item.get("Name") or "Unknown"
            year = item.get("ProductionYear") or "year?"
            if rating is not None and rating < args.min_imdb:
                low_rated_movies += 1
                paths = collect_all_paths_for_item(item, base_path=base_path, min_bytes=min_bytes)
                print(f"\nLow rating, removing: {title} ({year})  rating={rating:.1f} source={rsrc}")
                for p in paths:
                    if not args.delete:
                        print(f"Would delete (low rating): {p}")
                        low_rated_planned.append(str(p))
                    else:
                        ok, what = safe_remove(p, trash_dir=trash_dir, hard_delete=args.hard_delete)
                        if ok:
                            print(f"Deleting (low rating): {p}  [{what}]")
                            low_rated_files_removed += 1
                            try:
                                parent = p.parent
                                if parent.exists() and parent.is_dir() and not any(parent.iterdir()):
                                    parent.rmdir()
                                    print(f"Cleaned empty folder: {parent}")
                            except Exception:
                                pass
                        else:
                            print(f"Error deleting {p}: {what}")
                # do not include this item in duplicate grouping
                continue

        # If not culled, proceed to build duplicate groups
        cands = extract_candidates_from_item(item, base_path=base_path, min_bytes=min_bytes)
        for v in cands:
            groups.setdefault(v.group_key, []).append(v)

    multi = {k: vs for k, vs in groups.items() if len(vs) >= 2}

    if args.debug_groups:
        print(f"Found {len(multi)} groups with more than one version")
        for k, vs in sorted(multi.items(), key=lambda kv: (kv[0], -len(kv[1]))):
            print(f"\nGroup {k}  ({len(vs)} versions)")
            for v in vs:
                print(f"  - {v.pretty()}")

    total_multiversion = 0
    total_removed = 0
    planned: List[str] = []

    # Second pass, existing duplicate pruning
    for k, versions in multi.items():
        for v in versions:
            v.score = score_candidate(
                v,
                prefer_4k=args.prefer_4k,
                prefer_dolby_51=args.prefer_dolby_51,
                prefer_fullscreen=args.prefer_fullscreen,
            )
        ordered = sorted(versions, key=lambda x: (x.score, x.size_bytes or 0), reverse=True)
        best = ordered[0]
        losers = ordered[1:]
        total_multiversion += 1

        print(f"\n{best.title} ({best.year or 'year?'})  group={k}  versions={len(versions)}")
        for v in ordered:
            mark = "✓" if v is best else " "
            print(f"  {mark} score={v.score:4d}  {v.pretty()}")

        for v in losers:
            if not v.path:
                continue
            p = Path(v.path)
            if not args.delete:
                print(f"Would delete: {p}")
                planned.append(str(p))
            else:
                ok, what = safe_remove(p, trash_dir=trash_dir, hard_delete=args.hard_delete)
                if ok:
                    print(f"Deleting: {p}  [{what}]")
                    total_removed += 1
                    try:
                        parent = p.parent
                        if parent.exists() and parent.is_dir() and not any(parent.iterdir()):
                            parent.rmdir()
                            print(f"Cleaned empty folder: {parent}")
                    except Exception:
                        pass
                else:
                    print(f"Error deleting {p}: {what}")

    # Summary
    print("\nSummary")
    print(f"  Movies scanned: {total_items}")
    if args.min_imdb is not None:
        print(f"  Movies below IMDb threshold: {low_rated_movies}  (threshold={args.min_imdb})")
        if args.delete:
            print(f"  Files removed for low rated: {low_rated_files_removed}")
            if trash_dir and not args.hard_delete:
                print(f"  Low rated moved to: {trash_dir}")
        else:
            if low_rated_planned:
                print("  These low rated files would be deleted:")
                for p in low_rated_planned:
                    print(f"    - {p}")
            else:
                print("  No low rated files matched")
    print(f"  Movies with multiple versions: {total_multiversion}")
    if args.delete:
        print(f"  Files removed as duplicates: {total_removed}")
        if trash_dir and not args.hard_delete:
            print(f"  Losers moved to: {trash_dir}")
    else:
        print("  DRY RUN MODE, no files were deleted")
        if planned:
            print("  These duplicate files would be deleted:")
            for p in planned:
                print(f"    - {p}")
        else:
            print("  No duplicates found to delete")


if __name__ == "__main__":
    try:
        main()
    except requests.HTTPError as e:
        print(f"HTTP error: {e}", file=sys.stderr)
        sys.exit(2)
    except KeyboardInterrupt:
        print("Interrupted", file=sys.stderr)
        sys.exit(130)

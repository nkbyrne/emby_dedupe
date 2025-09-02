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
}
AUDIO_HINT_WEIGHTS = {
    "atmos": 90,
    "truehd": 80,
    "dtshd": 70,
    "dts.hd": 70,
    "dts": 60,
    "ddp": 50,
    "eac3": 50,
    "flac": 45,
    "pcm": 45,
    "7.1": 40,
    "5.1": 30,
    "aac": 25,
    "ac3": 25,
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
        return f"{size:>9}  {res:>11}  {vcodec:8}  {audio:12}  {hdr:10}  {self.path or '(no path)'}"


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


def score_candidate(v: VersionCandidate, prefer_4k: bool) -> int:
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
    # audio
    for a in v.audio_codecs:
        score += AUDIO_HINT_WEIGHTS.get(a.lower(), 0)
    if v.audio_layout:
        if re.search(r"\b7\.1\b", v.audio_layout):
            score += 40
        elif re.search(r"\b5\.1\b", v.audio_layout):
            score += 30
    # source hints
    for s in v.source_hints:
        score += SOURCE_HINT_WEIGHTS.get(s.lower(), 0)
    # prefer 4k flag
    if prefer_4k and v.height and v.height >= 2000:
        score += 60
    # size as tiebreaker
    if v.size_bytes:
        score += int((v.size_bytes / (1024 ** 3)) * 5)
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
                # ask for everything useful, Emby ignores unknown fields
                "Fields": "Path,MediaSources,MediaStreams,ProductionYear,ProviderIds,SortName,Name",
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
    # prefer stable provider IDs for grouping
    pids = item.get("ProviderIds") or {}
    for key in ("Tmdb", "Imdb", "TmdbId", "ImdbId"):
        val = pids.get(key) or item.get(key)
        if val:
            k = key.lower().replace("id", "")
            return f"{k}:{val}"
    return None


def fallback_title_year_key(item: Dict) -> Optional[str]:
    # build key from SortName or Name plus ProductionYear
    year = item.get("ProductionYear")
    name = item.get("SortName") or item.get("Name")
    if not name:
        # try to infer from path directory name like "Title (2017)"
        path = item.get("Path")
        if path:
            m = re.search(r"([^/\\]+)\s*\((19|20)\d{2}\)", Path(path).parent.name)
            if m:
                name = m.group(1)
                year = int(m.group(2))
    if not name:
        return None
    # normalize name
    base = re.sub(r"[^a-z0-9]+", ".", name.lower()).strip(".")
    if year:
        return f"title:{base}.{year}"
    else:
        return f"title:{base}"


def extract_candidates_from_item(item: Dict, base_path: Optional[Path], min_bytes: int) -> List[VersionCandidate]:
    gid = provider_group_key(item) or fallback_title_year_key(item)
    if not gid:
        return []

    title = item.get("Name") or ""
    year = item.get("ProductionYear")
    base_item_path = item.get("Path")

    cands: List[VersionCandidate] = []

    # prefer MediaSources when present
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
            # pull streams
            for st in ms.get("MediaStreams") or []:
                t = st.get("Type")
                if t == "Video":
                    v.width = v.width or st.get("Width")
                    v.height = v.height or st.get("Height")
                    vc = st.get("Codec")
                    if vc:
                        v.video_codec = str(vc).lower()
                    # detect HDR from various fields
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
            # add hints from filename
            src_h, aud_h, hdr_h = detect_hints_from_path(v.path)
            v.source_hints = src_h
            for a in aud_h:
                if a not in v.audio_codecs:
                    v.audio_codecs.append(a)
            if not v.hdr_hint and hdr_h:
                v.hdr_hint = hdr_h
            # filters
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
                # keep if stat fails, Emby might point to offline storage
                pass
            cands.append(v)

    else:
        # no MediaSources, fall back to item level path only
        if base_item_path:
            p = Path(base_item_path)
            if base_path:
                try:
                    p.resolve().relative_to(base_path)
                except Exception:
                    return []
            if p.suffix.lower() in VIDEO_EXTS:
                src_h, aud_h, hdr_h = detect_hints_from_path(base_item_path)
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


def main():
    ap = argparse.ArgumentParser(description="Delete lower quality duplicate movies using Emby metadata, grouped across items")
    ap.add_argument("--emby-url", required=True, help="Base URL, for example http://pc.lan:8096")
    ap.add_argument("--api-key", required=True, help="Emby API key")
    ap.add_argument("--library-id", help="Optional library ParentId to limit the scan")
    ap.add_argument("--base-path", help="Only act on files under this path, safety net")
    ap.add_argument("--min-size-mb", type=int, default=100, help="Ignore files smaller than this size")
    ap.add_argument("--prefer-4k", action="store_true", help="Prefer 2160p even if smaller")
    ap.add_argument("--delete", action="store_true", help="Perform deletions or moves, default is dry run")
    ap.add_argument("--trash-dir", help="If set, move losers here instead of unlinking")
    ap.add_argument("--hard-delete", action="store_true", help="Unlink losers instead of moving to trash")
    ap.add_argument("--debug-groups", action="store_true", help="Print group keys and members that were found")
    args = ap.parse_args()

    client = EmbyClient(args.emby_url, args.api_key)
    base_path = Path(args.base_path).resolve() if args.base_path else None
    trash_dir = Path(args.trash_dir).resolve() if args.trash_dir else None
    min_bytes = args.min_size_mb * 1024 * 1024

    # gather all candidates, grouped by logical movie key
    groups: Dict[str, List[VersionCandidate]] = {}
    total_items = 0

    for item in client.iter_movies(library_id=args.library_id):
        total_items += 1
        cands = extract_candidates_from_item(item, base_path=base_path, min_bytes=min_bytes)
        for v in cands:
            groups.setdefault(v.group_key, []).append(v)

    # filter to groups with multiple versions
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

    for k, versions in multi.items():
        # score all
        for v in versions:
            v.score = score_candidate(v, prefer_4k=args.prefer_4k)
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
                    # clean empty parent dir
                    try:
                        parent = p.parent
                        if parent.exists() and parent.is_dir() and not any(parent.iterdir()):
                            parent.rmdir()
                            print(f"Cleaned empty folder: {parent}")
                    except Exception:
                        pass
                else:
                    print(f"Error deleting {p}: {what}")

    print("\nSummary")
    print(f"  Movies scanned: {total_items}")
    print(f"  Movies with multiple versions: {total_multiversion}")
    if args.delete:
        print(f"  Files removed: {total_removed}")
        if trash_dir and not args.hard_delete:
            print(f"  Losers moved to: {trash_dir}")
    else:
        print("  DRY RUN MODE: no files were deleted")
        if planned:
            print("  These files would be deleted:")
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


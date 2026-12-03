#!/usr/bin/env python3
"""Present a TorBox WebDAV mount as a clean, de-duplicated library.

The mount is read-only and its names are scene release names: duplicated
releases of the same film, the same episode in three languages, folders Silo's
matcher cannot turn into titles. This script never touches TorBox. It walks the
mount and writes a second tree of *symlinks* whose names follow the Plex/TRaSH
convention, keeping one release per film and per episode:

    /clean/Movies/Dune Part Two (2024) {tmdb-693134}/
        Dune Part Two (2024) {tmdb-693134} [WEB-DL-2160p][DV HDR][DDP 5.1][ENG][HEVC 10bit]-NTb.mkv
    /clean/Series/Silo (2023) {tmdb-125988}/Season 03/
        Silo - S03E01 - The Drive.mkv

Silo follows symlinks: the link name is what it parses, the target is what it
reads. So the library looks clean while nothing is copied, renamed or deleted.

Environment:
    TORBOX_SOURCE        mount to read            (default /src)
    TORBOX_CLEAN         tree to write            (default /clean)
    TORBOX_TARGET_PREFIX path the consumer sees   (default /torbox)
    TORBOX_TMDB_API_KEY  optional; adds {tmdb-id} and real episode titles
    TORBOX_REBUILD_HOURS rebuild interval         (default 6, 0 = once)
"""

from __future__ import annotations

import json
import os
import re
import shutil
import sys
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from collections import deque
from concurrent.futures import ThreadPoolExecutor

SOURCE = os.environ.get("TORBOX_SOURCE", "/src")
CLEAN = os.environ.get("TORBOX_CLEAN", "/clean")
TARGET_PREFIX = os.environ.get("TORBOX_TARGET_PREFIX", "/torbox").rstrip("/")
TMDB_KEY = os.environ.get("TORBOX_TMDB_API_KEY", "").strip()
# Optional: ask the media server to rescan right after a rebuild, while the
# mount's directory cache is still warm from the crawl.
SILO_URL = os.environ.get("TORBOX_SILO_URL", "").rstrip("/")
SILO_KEY = os.environ.get("TORBOX_SILO_API_KEY", "").strip()
SILO_LIBRARY = os.environ.get("TORBOX_SILO_LIBRARY_ID", "4").strip()
REBUILD_HOURS = float(os.environ.get("TORBOX_REBUILD_HOURS", "6") or 6)
# Where the fast drive's own library is mounted, so anything already there is
# not linked a second time through WebDAV. Colon separated.
LOCAL_ROOTS = [part for part in os.environ.get("TORBOX_LOCAL_ROOTS", "").split(":") if part.strip()]

VIDEO_EXT = {
    ".mkv", ".mp4", ".m4v", ".avi", ".mov", ".ts", ".m2ts", ".webm",
    ".wmv", ".flv", ".mpg", ".mpeg", ".m2v", ".ogv", ".divx", ".vob",
}
SUBTITLE_EXT = {".srt", ".ass", ".ssa", ".vtt", ".sub"}

SKIP_DIR_NAMES = {"sample", "samples", "extras", "featurettes", "trailers", "subs", "sub", "subtitles"}

# Two-letter/word language tags. Only tokens from the *technical* tail of a name
# are considered, so a title word like "fin" cannot be mistaken for Finnish.
LANG_TOKENS = {
    "eng": "ENG", "english": "ENG", "ita": "ITA", "italian": "ITA",
    "fre": "FRE", "fra": "FRE", "french": "FRE", "truefrench": "FRE", "vostfr": "VOSTFR",
    "ger": "GER", "deu": "GER", "german": "GER",
    "spa": "SPA", "esp": "SPA", "spanish": "SPA", "latino": "LAT", "castellano": "SPA",
    "rus": "RUS", "russian": "RUS", "jpn": "JPN", "japanese": "JPN",
    "kor": "KOR", "korean": "KOR", "chi": "CHI", "zho": "CHI", "chinese": "CHI",
    "hindi": "HIN", "tamil": "TAM", "telugu": "TEL", "pol": "POL", "dut": "DUT", "nld": "DUT",
    "swe": "SWE", "nor": "NOR", "dan": "DAN", "fin": "FIN", "por": "POR", "pob": "POR",
    "hun": "HUN", "cze": "CZE", "tur": "TUR", "ara": "ARA", "ukr": "UKR",
    "multi": "MULTi", "dual": "DUAL",
}

RESOLUTION_RE = re.compile(r"(?i)\b(2160p|1080p|1080i|720p|576p|480p|4k|uhd)\b")
SOURCE_RE = re.compile(
    r"(?i)\b(remux|bluray|blu-ray|bdrip|brrip|web-dl|webdl|webrip|hdtv|pdtv|dvdrip|dvd|hdrip|amzn|nf|dsnp|atvp|hmax|pmtp|max)\b"
)
CODEC_RE = re.compile(r"(?i)\b(x265|h\.?265|hevc|x264|h\.?264|avc|av1|xvid|divx|vp9|mpeg2)\b")
BITDEPTH_RE = re.compile(r"(?i)\b(10|8|12)[ .]?bit\b")
HDR_RE = re.compile(r"(?i)\b(dv|dovi|dolby[ .]?vision|hdr10\+|hdr10|hdr|hlg)\b")
AUDIO_RE = re.compile(
    r"(?i)\b(ddp|dd\+|eac3|dd|ac3|aac|dts[- .]?hd[- .]?ma|dts[- .]?hd|dts[- .]?x|dts|truehd|atmos|flac|opus|mp3|lpcm|pcm)\b"
)
CHANNELS_RE = re.compile(r"(?i)(?:^|[ ._-])([1-9])[ .]?([01])(?:$|[ ._-])")
EDITION_RE = re.compile(r"(?i)\b(remastered|director'?s[ .]cut|extended|unrated|uncut|theatrical|imax|special[ .]edition|ultimate[ .]edition)\b")

SEASON_EP_RE = re.compile(r"(?i)(?:^|[^A-Za-z0-9])?S(\d{1,2})[ ._-]?E(\d{1,3})(?:[ ._-]?-?E?(\d{1,3}))?\b")
SEASON_ONLY_RE = re.compile(r"(?i)\bS(?:eason)?[ ._-]?(\d{1,2})(?![ ._-]?E\d)")
X_EP_RE = re.compile(r"(?i)\b(\d{1,2})x(\d{1,3})\b")
EP_ONLY_RE = re.compile(r"(?i)(?:^|[ ._-])(?:E|EP|Episode)[ ._-]?(\d{1,3})(?:$|[ ._-])")
BARE_EP_RE = re.compile(r"^(\d{1,3})$")
YEAR_RE = re.compile(r"(?:^|[\s(\[._-])((?:19|20)\d{2})(?:[\s)\]_.-]|$)")
SITE_PREFIX_RE = re.compile(
    r"(?i)^\s*(?:www\.[a-z0-9-]+(?:\.[a-z0-9-]+)*\.[a-z]{2,6}|[a-z0-9-]+\.(?:org|com|net|tv|cc|xyz|to|info|me))\s*(?:[-–|]\s*)?"
)
GROUP_BRACKET_RE = re.compile(r"\[([A-Za-z0-9@._-]{2,20})\]$")
GROUP_DASH_RE = re.compile(r"-([A-Za-z0-9@]{2,20})$")


def log(message: str) -> None:
    print(f"namer: {message}", flush=True)


def normalize(text: str) -> str:
    text = unicodedata.normalize("NFKC", text)
    text = text.replace("_", " ").replace(".", " ")
    text = re.sub(r"[\[\]{}]", " ", text)
    return re.sub(r"\s+", " ", text).strip()


def safe_name(text: str, limit: int = 120) -> str:
    text = re.sub(r'[\\/:*?"<>|]', " ", text)
    text = re.sub(r"\s+", " ", text).strip()
    return text[:limit].strip(" .-")


def title_match_score(ours: str, theirs: str) -> float:
    """Share of our title's words that also appear in the candidate's title."""
    ours_tokens = {t for t in re.findall(r"[a-z0-9]+", ours.lower()) if len(t) > 1}
    their_tokens = {t for t in re.findall(r"[a-z0-9]+", (theirs or "").lower()) if len(t) > 1}
    if not ours_tokens or not their_tokens:
        return 0.0
    return len(ours_tokens & their_tokens) / len(ours_tokens)


def split_release(raw: str) -> dict:
    """Split a release name into title/year/season/episode plus the technical tail."""
    text = SITE_PREFIX_RE.sub("", raw)
    text = normalize(text)

    season = episode = episode_end = None
    cut = len(text)

    match = SEASON_EP_RE.search(text) or X_EP_RE.search(text)
    if match:
        season = int(match.group(1))
        episode = int(match.group(2))
        if match.re.groups >= 3 and match.group(3):
            episode_end = int(match.group(3))
        cut = min(cut, match.start())
    else:
        match = SEASON_ONLY_RE.search(text)
        if match:
            season = int(match.group(1))
            cut = min(cut, match.start())

    year = None
    year_match = YEAR_RE.search(text[:cut] if cut < len(text) else text)
    if year_match:
        year = int(year_match.group(1))
        cut = min(cut, year_match.start())

    head = text[:cut]
    tail = text[cut:]
    title = re.sub(r"\s+", " ", re.sub(r"(?i)\b(tmdb|imdb|tvdb)[-=]\w+\b", " ", head)).strip(" -–|")

    return {
        "title": title,
        "year": year,
        "season": season,
        "episode": episode,
        "episode_end": episode_end,
        "tail": tail,
    }


def quality_of(tail: str, name: str) -> dict:
    def first(pattern: re.Pattern, text: str) -> str:
        hit = pattern.search(text)
        return hit.group(1) if hit else ""

    tokens = re.findall(r"[A-Za-z0-9+]+", tail.lower())
    langs: list[str] = []
    for token in tokens:
        mapped = LANG_TOKENS.get(token)
        if mapped and mapped not in langs:
            langs.append(mapped)
    audio = first(AUDIO_RE, tail).upper()
    channels = ""
    channels_match = CHANNELS_RE.search(tail)
    if channels_match:
        channels = f"{channels_match.group(1)}.{channels_match.group(2)}"
    source = first(SOURCE_RE, tail).upper().replace("WEBDL", "WEB-DL")
    return {
        "resolution": first(RESOLUTION_RE, tail).lower(),
        "source": source,
        "codec": first(CODEC_RE, tail).upper(),
        "bitdepth": first(BITDEPTH_RE, tail),
        "hdr": first(HDR_RE, tail).upper(),
        "audio": audio,
        "channels": channels,
        "edition": first(EDITION_RE, tail).title(),
        "langs": langs,
        "group": release_group(name),
    }


def release_group(name: str) -> str:
    stem = os.path.splitext(name)[0]
    hit = GROUP_BRACKET_RE.search(stem)
    if hit:
        return hit.group(1)
    hit = GROUP_DASH_RE.search(stem)
    if hit:
        candidate = hit.group(1)
        # A codec/quality token after a dash is not a group (DTS-HD, WEB-DL).
        if not re.fullmatch(r"(?i)(hd|ma|dl|x265|x264|265|264|hevc|av1|atmos)", candidate):
            return candidate
    return ""


def quality_string(q: dict) -> str:
    parts = []
    src_res = "-".join(p for p in (q["source"], q["resolution"]) if p)
    if src_res:
        parts.append(f"[{src_res}]")
    if q["hdr"]:
        parts.append(f"[{q['hdr']}]")
    audio = " ".join(p for p in (q["audio"], q["channels"]) if p)
    if audio:
        parts.append(f"[{audio}]")
    primary = [lang for lang in q["langs"] if lang in {"ENG", "MULTi", "DUAL"}]
    if primary:
        parts.append(f"[{primary[0]}]")
    elif q["langs"]:
        parts.append(f"[{q['langs'][0]}]")
    codec = " ".join(p for p in (q["codec"], f"{q['bitdepth']}bit" if q["bitdepth"] else "") if p)
    if codec:
        parts.append(f"[{codec}]")
    return "".join(parts)


class Tmdb:
    """Cached TMDB client. Any failure degrades to naming without TMDB."""

    def __init__(self) -> None:
        self.available = bool(TMDB_KEY)
        self.cache_path = os.environ.get("TORBOX_TMDB_CACHE", "/config/tmdb-cache.json")
        try:
            with open(self.cache_path, "r", encoding="utf-8") as handle:
                self.cache: dict = json.load(handle)
        except Exception:
            self.cache = {"search": {}, "season": {}}
        self.cache.setdefault("search", {})
        self.cache.setdefault("season", {})
        self.dirty = False

    def pace(self) -> None:
        """Stay well inside TMDB's rate limit."""
        time.sleep(0.05)

    def save(self) -> None:
        if not self.available or not self.dirty:
            return
        try:
            with open(self.cache_path, "w", encoding="utf-8") as handle:
                json.dump(self.cache, handle)
        except Exception as err:
            log(f"tmdb cache write failed: {err}")

    def get(self, path: str, **params) -> dict | None:
        if not self.available:
            return None
        headers = {"Accept": "application/json"}
        if TMDB_KEY.startswith("eyJ"):  # v4 read token (JWT): header auth
            headers["Authorization"] = f"Bearer {TMDB_KEY}"
        else:
            params["api_key"] = TMDB_KEY
        url = f"https://api.themoviedb.org/3{path}?{urllib.parse.urlencode(params)}"
        for attempt in range(3):
            try:
                request = urllib.request.Request(url, headers=headers)
                with urllib.request.urlopen(request, timeout=20) as response:
                    payload = json.load(response)
                    return payload if isinstance(payload, dict) else None
            except urllib.error.HTTPError as err:
                if err.code == 429:
                    time.sleep(2 + attempt * 2)
                    continue
                if err.code != 404:
                    log(f"tmdb {path}: HTTP {err.code}")
                return None
            except Exception as err:
                log(f"tmdb {path}: {err}")
                return None
        return None

    def search(self, title: str, year: int | None, kind: str) -> dict | None:
        key = f"{kind}|{title.lower()}|{year or ''}"
        if key in self.cache["search"]:
            return self.cache["search"][key] or None
        endpoint = "/search/movie" if kind == "movie" else "/search/tv"
        params: dict[str, object] = {"query": title}
        if year:
            params["year" if kind == "movie" else "first_air_date_year"] = year
        payload = self.get(endpoint, **params)
        results = (payload or {}).get("results") or []
        if not results and year:
            # A year in the release name is the release year, not always TMDB's;
            # retry without it before giving up on the title.
            params.pop("year" if kind == "movie" else "first_air_date_year", None)
            payload = self.get(endpoint, **params)
            results = (payload or {}).get("results") or []
        # Take the first result that plausibly is this title: TMDB search is
        # fuzzy, and a wrong match is worse than no match, because the release
        # would be filed under someone else's film with someone else's artwork.
        hit = None
        for best in results[:5]:
            name = best.get("title") or best.get("name") or ""
            date = best.get("release_date") or best.get("first_air_date") or ""
            if title_match_score(title, name) < 0.6:
                continue
            if year and len(date) >= 4 and date[:4].isdigit() and abs(int(date[:4]) - year) > 1:
                continue
            hit = {"id": best.get("id"), "title": name, "date": date}
            break
        self.cache["search"][key] = hit
        self.dirty = True
        return hit

    def episode_title(self, show_id: int, season: int, episode: int) -> str:
        key = f"{show_id}|{season}"
        if key not in self.cache["season"]:
            payload = self.get(f"/tv/{show_id}/season/{season}")
            episodes = {}
            for entry in (payload or {}).get("episodes") or []:
                number = entry.get("episode_number")
                if isinstance(number, int):
                    episodes[str(number)] = entry.get("name") or ""
            self.cache["season"][key] = episodes
            self.dirty = True
        return (self.cache["season"].get(key) or {}).get(str(episode), "")


TMDB = Tmdb()


def list_dir(path: str) -> list[tuple[str, bool, int]]:
    """One directory listing: (name, is_dir, size). Never raises."""
    entries = []
    try:
        with os.scandir(path) as iterator:
            for entry in iterator:
                try:
                    if entry.is_dir(follow_symlinks=False):
                        entries.append((entry.name, True, 0))
                    elif entry.is_file(follow_symlinks=False):
                        entries.append((entry.name, False, entry.stat(follow_symlinks=False).st_size))
                except OSError:
                    continue
    except OSError as err:
        log(f"cannot list {path}: {err}")
    return entries


def walk_mount(workers: int) -> list[tuple[str, str, int]]:
    """Breadth-first crawl, several directories at a time.

    A WebDAV listing costs about a second, so a serial walk of a few thousand
    folders takes the best part of an hour; the same walk with a handful of
    concurrent listings finishes in minutes.
    """
    found: list[tuple[str, str, int]] = []
    queue: deque[tuple[str, int]] = deque([(SOURCE, 0)])
    done = 0
    with ThreadPoolExecutor(max_workers=workers) as pool:
        while queue:
            batch = []
            while queue and len(batch) < workers * 4:
                path, depth = queue.popleft()
                batch.append((path, depth, pool.submit(list_dir, path)))
            for path, depth, future in batch:
                done += 1
                for name, is_dir, size in future.result():
                    full = os.path.join(path, name)
                    if is_dir:
                        if depth < 3 and name.lower() not in SKIP_DIR_NAMES and not name.startswith("."):
                            queue.append((full, depth + 1))
                    else:
                        found.append((path, name, size))
                if done % 200 == 0:
                    log(f"listed {done} folders, {len(found)} files so far")
    log(f"listed {done} folders, {len(found)} files")
    return found


REGION_TAGS = {"us", "uk", "au", "ca", "usa", "gb"}


def title_tokens(text: str) -> frozenset:
    """Loose identity for matching a TorBox title against a local file name.

    Years, bracketed tags, punctuation, leading articles and region tags are
    dropped so "The Agency (2024)", "Agency 2024 1080p" and "The Office (US)"
    land on comparable word sets.
    """
    text = text.lower()
    # Scrapers drop apostrophes ("Schitts Creek"), TMDB keeps them; folding
    # them here is what lets the two sides of a comparison agree.
    text = re.sub(r"['\u2019`]", "", text)
    text = re.sub(r"[\(\[\{][^\)\]\}]*[\)\]\}]", " ", text)
    text = re.sub(r"\b(?:19|20)\d{2}\b", " ", text)
    text = re.sub(r"[^a-z0-9]+", " ", text)
    words = [
        word for word in text.split()
        if word not in {"the", "a", "an"} and word not in REGION_TAGS
    ]
    return frozenset(words)


def same_title(ours: frozenset, theirs: frozenset) -> bool:
    """Same show/film by words, allowing a disambiguator on one side.

    "the office" against "the office us" matches; "you" against "you me her"
    does not, because a one-word side only matches on an exact set.
    """
    if not ours or not theirs:
        return False
    if ours == theirs:
        return True
    if len(ours) <= len(theirs):
        return ours < theirs and len(ours) >= 2
    return theirs < ours and len(theirs) >= 2


def scan_local() -> tuple[list[tuple[frozenset, int | None]], list[tuple[frozenset, set]]]:
    """What the fast drive already has: films by title/year, shows by season.

    A show carries the set of seasons present locally; ``None`` in that set
    means a file with no season number, which counts as the whole show.
    """
    movies: list[tuple[frozenset, int | None]] = []
    shows: dict[frozenset, set] = {}
    files = 0
    for root in LOCAL_ROOTS:
        if not os.path.isdir(root):
            log(f"local root {root} is not mounted; ignoring it")
            continue
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames[:] = [
                name for name in dirnames
                if not name.startswith(".") and name.lower() not in {"complete", "incomplete", "radarr", "tv-sonarr"}
            ]
            relative = os.path.relpath(dirpath, root)
            top = relative.split(os.sep)[0].lower() if relative != "." else ""
            folder = split_release(os.path.basename(dirpath)) if dirpath != root else None
            for name in filenames:
                stem, extension = os.path.splitext(name)
                if extension.lower() not in VIDEO_EXT:
                    continue
                files += 1
                parsed = split_release(stem)
                title = parsed["title"] if len(parsed["title"] or "") >= 2 else (folder or {}).get("title", "")
                tokens = title_tokens(title or "")
                if not tokens:
                    continue
                season = parsed["season"] or (folder or {}).get("season")
                if not season:
                    found = re.search(r"(?i)season[ ._-]?(\d{1,2})", relative)
                    season = int(found.group(1)) if found else None
                if parsed["episode"] or season or top in {"shows", "tv", "series"}:
                    shows.setdefault(tokens, set()).add(int(season) if season else None)
                else:
                    # A film's year is the last year-like number in its folder
                    # name: "The Legend of 1900 (1998)" carries 1900 in the
                    # title, and taking the first one would date it wrongly and
                    # let the same film through twice.
                    numbers = re.findall(r"(?:19|20)\d{2}", os.path.basename(dirpath) or stem)
                    year = int(numbers[-1]) if numbers else (parsed["year"] or (folder or {}).get("year"))
                    movies.append((tokens, year))
    log(f"local: {files} files, {len(shows)} shows, {len(movies)} films on the fast drive")
    return movies, list(shows.items())


def local_duplicate(candidate: dict, movies: list, shows: list) -> bool:
    """True when the fast drive already has this film, or this season of a show."""
    tokens = title_tokens(candidate["title"])
    if not tokens:
        return False
    if candidate.get("media_kind", candidate["kind"]) == "episode":
        for local_tokens, seasons in shows:
            if not same_title(tokens, local_tokens):
                continue
            if None in seasons or int(candidate.get("season") or 0) in seasons:
                return True
        return False
    for local_tokens, year in movies:
        if not same_title(tokens, local_tokens):
            continue
        if year is None or candidate.get("year") in (None, year):
            return True
    return False


def collect() -> tuple[list[dict], dict[str, list[str]]]:
    """One candidate per playable file, plus every file name per directory.

    The directory map exists so sidecar subtitles can be found without a second
    listing of the mount: one round-trip per title would cost more than the
    whole crawl.
    """
    candidates: list[dict] = []
    files_seen = 0
    listings = walk_mount(int(os.environ.get("TORBOX_WALK_WORKERS", "8") or 8))
    directory_files: dict[str, list[str]] = {}
    for root, name, _size in listings:
        directory_files.setdefault(root, []).append(name)

    for root, name, size in listings:
        stem, extension = os.path.splitext(name)
        if extension.lower() not in VIDEO_EXT:
            continue
        if re.search(r"(?i)\b(sample|trailer|creditless|opening|ending|ncop|nced|preview|featurette)\b", stem):
            continue
        if size < 50 * 1024 * 1024:
            continue
        files_seen += 1

        path = os.path.join(root, name)
        folder = os.path.basename(root) if root != SOURCE else ""
        folder_parts = split_release(folder) if folder else None

        own = split_release(stem)
        info = dict(own)
        # Inherit what the file name leaves out from the release folder.
        if folder_parts:
            if not info["season"] and folder_parts["season"]:
                info["season"] = folder_parts["season"]
                info["tail"] = f"{info['tail']} {folder_parts['tail']}"
            if not info["episode"]:
                bare = BARE_EP_RE.match(stem.strip()) or EP_ONLY_RE.search(stem)
                if bare:
                    info["episode"] = int(bare.group(1))
            if folder_parts["episode"] and not info["episode"]:
                info["episode"] = folder_parts["episode"]
            if (not info["title"] or len(info["title"]) < 2) or folder_parts["episode"]:
                info["title"] = folder_parts["title"]
                info["year"] = info["year"] or folder_parts["year"]
        # A file name that is just the episode title keeps the folder's title.
        if folder_parts and folder_parts["season"] and not folder_parts["episode"]:
            info["title"] = folder_parts["title"]
            info["year"] = info["year"] or folder_parts["year"]

        if not info["title"] or len(info["title"]) < 2:
            continue
        info["kind"] = "episode" if info["season"] and info["episode"] else "movie"
        info["quality"] = quality_of(info["tail"], name)
        info.update({"path": path, "size": size, "name": name})
        candidates.append(info)

    log(f"walked {files_seen} video files, {len(candidates)} usable")
    return candidates, directory_files


def resolve_identities(candidates: list[dict]) -> None:
    """One TMDB lookup per distinct title, applied to every file of it.

    33k files share a few thousand titles; asking per file would spend an hour
    on requests that all return the same answer.
    """
    groups: dict[tuple, list[dict]] = {}
    for candidate in candidates:
        key = (candidate["kind"], re.sub(r"[^a-z0-9]+", "", candidate["title"].lower()), candidate["year"] or "")
        groups.setdefault(key, []).append(candidate)

    resolved = 0
    for index, group in enumerate(groups.values(), 1):
        first = group[0]
        hit = TMDB.search(first["title"], first["year"], first["kind"])
        media_kind = first["kind"]
        if not hit:
            # A season pack ripped as one file, or a show whose file carries no
            # SxxEyy, parses as a film; ask TMDB the other way before dropping it.
            alternate = "episode" if first["kind"] == "movie" else "movie"
            alt_hit = TMDB.search(first["title"], first["year"], alternate)
            if alt_hit and alt_hit.get("id"):
                hit, media_kind = alt_hit, alternate
        if hit and hit.get("id"):
            resolved += 1
            date = str(hit.get("date") or "")
            year = int(date[:4]) if len(date) >= 4 and date[:4].isdigit() else None
            for candidate in group:
                candidate["tmdb"] = hit["id"]
                candidate["media_kind"] = media_kind
                if hit.get("title"):
                    candidate["title"] = hit["title"]
                if not candidate.get("year") and year:
                    candidate["year"] = year
        if index % 200 == 0:
            log(f"tmdb: {index}/{len(groups)} titles, {resolved} resolved")
        TMDB.pace()
    log(f"tmdb: {len(groups)} titles, {resolved} resolved")
    if len(groups) >= 20 and resolved == 0:
        # Every lookup failed: TMDB is down or the key is wrong. Publishing the
        # filtered result would empty the library, so fall back to unfiltered.
        log("tmdb answered nothing; publishing without its filter this pass")
        TMDB.available = False


def score(candidate: dict) -> float:
    """Higher is better: resolution, then source, then codec, language, size.

    Size only breaks ties between releases that are otherwise equal — it is a
    rough bitrate proxy at that point, not a quality signal on its own.
    """
    quality = candidate["quality"]
    resolution = {
        "2160p": 4, "4k": 4, "uhd": 4, "1080p": 3, "1080i": 2, "720p": 2, "576p": 1, "480p": 0,
    }.get(quality["resolution"], 1)
    source = {
        "REMUX": 6, "BLURAY": 5, "BLU-RAY": 5, "BDRIP": 4, "BRRIP": 4, "WEB-DL": 3,
        "WEBDL": 3, "WEBRIP": 2, "HDTV": 1, "PDTV": 1, "DVDRIP": 1, "HDRIP": 1,
    }.get(quality["source"], 2)
    modern_codec = 1 if quality["codec"] in {"X265", "HEVC", "H.265", "AV1"} else 0
    english = 1 if {"ENG", "MULTi", "DUAL"} & set(quality["langs"]) else 0
    return resolution * 100000 + source * 10000 + modern_codec * 1000 + english * 500 + min(candidate["size"] / 1024 ** 3, 99)


def winners_of(candidates: list[dict]) -> tuple[dict[str, dict], int]:
    """Best release per film/episode, dropping anything TMDB could not identify.

    A release whose title does not resolve to a TMDB entry can have no artwork,
    year or episode name, so it would only land in the library as an unmatched
    card. With a TMDB key configured those are left out of the tree entirely.
    """
    groups: dict[str, list[dict]] = {}
    unidentified = 0
    for candidate in candidates:
        if TMDB.available and not candidate.get("tmdb"):
            unidentified += 1
            continue
        media_kind = candidate.get("media_kind", candidate["kind"])
        has_episode = bool(candidate.get("season") and candidate.get("episode"))
        if media_kind == "episode" and not has_episode:
            # A show with no episode number cannot be filed into a season
            # folder or given an episode name, so it is not published.
            unidentified += 1
            continue
        if media_kind == "movie" and has_episode:
            # The name says episode but TMDB says film: the match is wrong.
            unidentified += 1
            continue
        ident = candidate.get("tmdb") or re.sub(r"[^a-z0-9]+", "", candidate["title"].lower())
        if candidate["kind"] == "movie":
            key = f"movie|{ident}|{candidate['year'] or ''}"
        else:
            key = f"episode|{ident}|{candidate['season']}|{candidate['episode']}"
        groups.setdefault(key, []).append(candidate)
    winners = {}
    for key, options in groups.items():
        options.sort(key=score, reverse=True)
        winners[key] = options[0]
    return winners, unidentified


def target_for(path: str) -> str:
    return f"{TARGET_PREFIX}/{os.path.relpath(path, SOURCE)}"


def prune(keep: set[str]) -> int:
    """Remove links this pass did not produce, so the tree follows TorBox.

    Walks the clean tree only — never the mount — because a stat through the
    mount costs a round trip and a deletion does not need one.
    """
    removed = 0
    for root, dirs, files in os.walk(CLEAN, topdown=False, followlinks=False):
        for name in files:
            path = os.path.join(root, name)
            if os.path.islink(path) and path not in keep:
                try:
                    os.unlink(path)
                    removed += 1
                except OSError:
                    pass
        if root != CLEAN:
            try:
                os.rmdir(root)
            except OSError:
                pass
    return removed


def write_tree(winners: dict[str, dict], directory_files: dict[str, list[str]]) -> tuple[int, int, int, int]:
    # /clean is a bind mount of a host folder, so it can neither be renamed over
    # nor replaced; the tree is written in place and stale links are pruned at
    # the end.
    os.makedirs(CLEAN, exist_ok=True)
    movies = episodes = subtitles = 0
    expected: set[str] = set()

    for candidate in winners.values():
        quality = quality_string(candidate["quality"])
        group = f"-{candidate['quality']['group']}" if candidate["quality"]["group"] else ""
        tmdb = f" {{tmdb-{candidate.get('tmdb')}}}" if candidate.get("tmdb") else ""
        year = f" ({candidate['year']})" if candidate.get("year") else ""
        extension = os.path.splitext(candidate["name"])[1]

        if candidate["kind"] == "movie":
            folder = safe_name(f"{candidate['title']}{year}{tmdb}")
            filename = safe_name(f"{candidate['title']}{year}{tmdb} {quality}{group}{extension}")
            destination_dir = os.path.join(CLEAN, "Movies", folder)
            movies += 1
        else:
            show = safe_name(f"{candidate['title']}{year}{tmdb}")
            episode_title = ""
            if candidate.get("tmdb"):
                episode_title = safe_name(TMDB.episode_title(candidate["tmdb"], candidate["season"], candidate["episode"]), 90)
            stamp = f"S{candidate['season']:02d}E{candidate['episode']:02d}"
            if candidate.get("episode_end"):
                stamp += f"-E{candidate['episode_end']:02d}"
            middle = f" - {episode_title}" if episode_title else ""
            # Same quality suffix as films: resolution, source, HDR, audio,
            # language, codec and group, so a release stays identifiable.
            filename = safe_name(f"{candidate['title']} - {stamp}{middle} {quality}{group}{extension}")
            destination_dir = os.path.join(CLEAN, "Series", show, f"Season {candidate['season']:02d}")
            episodes += 1

        os.makedirs(destination_dir, exist_ok=True)
        destination = os.path.join(destination_dir, filename)
        expected.add(destination)
        if not os.path.lexists(destination):
            os.symlink(target_for(candidate["path"]), destination)

        stem = os.path.splitext(destination)[0]
        origin = os.path.dirname(candidate["path"])
        origin_stem = os.path.splitext(candidate["name"])[0]
        for entry in directory_files.get(origin, []):
            entry_stem, entry_ext = os.path.splitext(entry)
            if entry_ext.lower() not in SUBTITLE_EXT or not entry_stem.startswith(origin_stem):
                continue
            link = f"{stem}{entry[len(origin_stem):]}"
            expected.add(link)
            if os.path.lexists(link):
                continue
            try:
                os.symlink(target_for(os.path.join(origin, entry)), link)
                subtitles += 1
            except OSError:
                pass

    if not expected:
        # Nothing to publish. Pruning here would delete the whole library, so a
        # bad pass (TMDB down, mount half-read) leaves the old tree alone.
        log("nothing to publish this pass; leaving the existing tree untouched")
        return movies, episodes, subtitles, 0
    removed = prune(expected)
    return movies, episodes, subtitles, removed


def build_once() -> bool:
    if not os.path.isdir(SOURCE):
        log(f"{SOURCE} is missing; leaving {CLEAN} alone")
        return False
    try:
        if not os.listdir(SOURCE):
            log(f"{SOURCE} is empty (mount down?); leaving {CLEAN} alone")
            return False
    except OSError as err:
        log(f"cannot list {SOURCE}: {err}; leaving {CLEAN} alone")
        return False

    started = time.time()
    candidates, directory_files = collect()
    if not candidates:
        log("no usable video files; leaving the existing tree alone")
        return False
    if TMDB.available:
        resolve_identities(candidates)
    winners, unidentified = winners_of(candidates)
    if unidentified:
        log(f"left out {unidentified} files whose title has no TMDB match")
    if LOCAL_ROOTS:
        movies, shows = scan_local()
        before = len(winners)
        winners = {
            key: value for key, value in winners.items()
            if not local_duplicate(value, movies, shows)
        }
        if before != len(winners):
            log(f"{before - len(winners)} releases not linked: already on the fast drive")
    movies, episodes, subtitles, removed = write_tree(winners, directory_files)
    log(
        f"built {CLEAN}: {movies} movies, {episodes} episodes, {subtitles} subtitles, "
        f"{len(candidates) - len(winners)} duplicates dropped, {removed} stale links removed, "
        f"{time.time() - started:.0f}s"
    )
    trigger_scan()
    TMDB.save()
    return True


def trigger_scan() -> None:
    """Ask Silo to rescan the library, right after the tree was rewritten.

    Doing it here means the walk lands while rclone's directory cache is still
    warm from the crawl, instead of hours later when every symlink resolution
    costs a fresh WebDAV listing.
    """
    if not (SILO_URL and SILO_KEY):
        return
    url = f"{SILO_URL}/api/v2/scan"
    body = json.dumps({"library_id": SILO_LIBRARY}).encode()
    request = urllib.request.Request(
        url, data=body, method="POST",
        headers={"Authorization": f"Bearer {SILO_KEY}", "Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            log(f"asked Silo to rescan library {SILO_LIBRARY}: HTTP {response.status}")
    except Exception as err:
        log(f"could not ask Silo to rescan: {err}")


def main() -> int:
    log(
        f"watching {SOURCE} -> {CLEAN}, links use {TARGET_PREFIX}, "
        f"tmdb={'on' if TMDB.available else 'off'}"
    )
    while True:
        try:
            built = build_once()
        except Exception as err:  # one bad build must not kill the service
            log(f"build failed: {err}")
            built = False
        if REBUILD_HOURS <= 0:
            return 0
        # A pass that could not read its source (the mount is still coming up)
        # retries in two minutes instead of leaving the tree stale for a whole
        # rebuild interval.
        time.sleep(int(REBUILD_HOURS * 3600) if built else 120)


if __name__ == "__main__":
    sys.exit(main())

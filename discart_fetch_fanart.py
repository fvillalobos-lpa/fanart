#!/usr/bin/env python3
"""
kodi_discart_fetcher.py

Walks a Kodi music library (Artist/Album folder layout), looks up each
album on MusicBrainz to get a release-group MBID, then queries fanart.tv
for disc art (cdart) and saves it as cdart.png in the album folder.

Usage:
    python kodi_discart_fetcher.py --library "D:/Music" --api-key YOUR_FANART_KEY
    python kodi_discart_fetcher.py --library "D:/Music" --api-key YOUR_FANART_KEY --dry-run
    python kodi_discart_fetcher.py --library "D:/Music" --api-key YOUR_FANART_KEY --overwrite

Requirements:
    pip install requests mutagen

Notes:
    - MusicBrainz requires a descriptive User-Agent and a max of ~1 req/sec.
      This script respects that automatically; do not remove the sleep calls.
    - fanart.tv free personal keys are rate-limited per their ToS; this script
      makes one call per album, which is well within normal limits.
    - Run with --dry-run first to see what would be matched/downloaded
      without writing any files.
"""

import argparse
import csv
import os
import re
import sys
import time
from pathlib import Path

import requests
from mutagen import File as MutagenFile

RETRYABLE_STATUS_CODES = {429, 500, 502, 503, 504}


def request_with_retry(session: requests.Session, url: str, params: dict,
                        max_retries: int = 3, base_delay: float = 2.0, timeout: int = 15):
    """GETs a URL, retrying with exponential backoff on transient errors
    (connection issues, timeouts, or 429/500/502/503/504 responses).
    Returns the response object, or None if all retries are exhausted."""
    for attempt in range(max_retries + 1):
        try:
            resp = session.get(url, params=params, timeout=timeout)
        except requests.RequestException as e:
            if attempt == max_retries:
                print(f"    [request] failed after {max_retries} retries: {e}")
                return None
            time.sleep(base_delay * (2 ** attempt))
            continue

        if resp.status_code in RETRYABLE_STATUS_CODES:
            if attempt == max_retries:
                print(f"    [request] HTTP {resp.status_code} after {max_retries} retries, giving up")
                return resp
            wait = base_delay * (2 ** attempt)
            print(f"    [request] HTTP {resp.status_code}, retrying in {wait:.0f}s...")
            time.sleep(wait)
            continue

        return resp

    return None

MB_SEARCH_URL = "https://musicbrainz.org/ws/2/release-group/"
FANART_ALBUM_URL = "https://webservice.fanart.tv/v3/music/albums/{mbid}"
USER_AGENT = "KodiDiscartFetcher/1.0 (personal-use script)"
MB_DELAY_SECONDS = 1.1  # MusicBrainz asks for max 1 req/sec; pad slightly

CLEAN_SUFFIX_PATTERNS = [
    r"\([^)]*\b(?:deluxe|remaster\w*|expanded|special edition|bonus|anniversary|mono|stereo|edition|version)\b[^)]*\)",
    r"\[[^\]]*\]",
    r"\bdisc\s*\d+\b",
    r"\bvol(?:ume|\.)?\s*\d+\b",
]


def clean_album_name(name: str) -> str:
    """Strip common suffixes (Deluxe Edition, Remaster, [FLAC], Disc N, etc.)
    that hurt MusicBrainz matching but aren't part of the canonical title."""
    cleaned = name
    for pattern in CLEAN_SUFFIX_PATTERNS:
        cleaned = re.sub(pattern, "", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r"[-:,]\s*$", "", cleaned).strip()
    return cleaned


def strip_artist_prefix(artist: str, album: str) -> str:
    """Removes a leading 'Artist ' prefix from album titles (common in tags
    for compilations, e.g. album tag = 'The Beatles 1962 – 1966'), but never
    touches genuinely self-titled albums where album == artist."""
    if album.strip().lower() == artist.strip().lower():
        return album
    prefix = artist.strip() + " "
    if album.lower().startswith(prefix.lower()):
        return album[len(prefix):].strip(" -:")
    return album


AUDIO_EXTENSIONS = {".mp3", ".flac", ".m4a", ".ogg", ".wma", ".aac", ".opus"}


def read_tags_from_folder(folder: Path):
    """Reads artist/album tags from the first audio file found in a folder.
    Returns (artist, album) or (None, None) if no usable tags found."""
    for entry in sorted(folder.iterdir()):
        if entry.suffix.lower() not in AUDIO_EXTENSIONS:
            continue
        try:
            audio = MutagenFile(entry, easy=True)
        except Exception:
            continue
        if not audio or not audio.tags:
            continue

        tags = audio.tags
        # Prefer album artist over track artist (handles "various artists" comps better)
        artist = None
        for key in ("albumartist", "album artist", "artist"):
            if key in tags and tags[key]:
                artist = tags[key][0]
                break
        album = None
        if "album" in tags and tags["album"]:
            album = tags["album"][0]

        if artist and album:
            return artist, album
    return None, None


def has_audio_files(folder: Path) -> bool:
    try:
        return any(e.suffix.lower() in AUDIO_EXTENSIONS for e in folder.iterdir() if e.is_file())
    except OSError:
        return False


def process_album_dir(fallback_artist: str, album_dir: Path):
    """Reads real artist/album from tags. If tags are missing, tries to split
    'Genre - Artist - Album' style folder names; otherwise falls back to the
    parent folder name as artist."""
    artist, album = read_tags_from_folder(album_dir)
    if artist and album:
        return artist, album, album_dir

    parts = [p.strip() for p in album_dir.name.split(" - ") if p.strip()]
    if len(parts) >= 2:
        return parts[-2], parts[-1], album_dir

    return fallback_artist, album_dir.name, album_dir


def find_album_folders(library_root: Path, max_depth: int = 5):
    """Yields (artist, album, folder_path). Recurses from the library root
    until it finds a folder containing audio files directly — that folder
    is treated as the album. This handles mixed depths in the same library:
    flat 'Artist - Album' folders right under the root, artist folders one
    level deep, and genre-bucket folders two or more levels deep, all
    without needing to know the layout in advance."""

    def walk(dir_path: Path, fallback_artist: str, depth: int):
        if has_audio_files(dir_path):
            yield process_album_dir(fallback_artist, dir_path)
            return  # don't descend further into a folder we've already treated as an album

        if depth >= max_depth:
            return

        try:
            subdirs = [d for d in sorted(dir_path.iterdir()) if d.is_dir()]
        except OSError:
            return

        for sub in subdirs:
            yield from walk(sub, dir_path.name, depth + 1)

    yield from walk(library_root, library_root.name, 0)


def musicbrainz_lookup(artist: str, album: str, session: requests.Session):
    """Returns the best-guess release-group MBID for artist+album, or None."""
    query_album = clean_album_name(strip_artist_prefix(artist, album))
    query = f'artist:"{artist}" AND releasegroup:"{query_album}"'
    params = {"query": query, "fmt": "json", "limit": 5}

    resp = request_with_retry(session, MB_SEARCH_URL, params)
    if resp is None or resp.status_code != 200:
        return None

    data = resp.json()
    groups = data.get("release-groups", [])
    if not groups:
        return None

    # Take the highest-scored result; MusicBrainz returns them pre-sorted by score.
    best = groups[0]
    return best.get("id")


def fanart_get_album_art(mbid: str, api_key: str, session: requests.Session):
    """Returns a dict {'cdart': url_or_None, 'albumcover': url_or_None} —
    the highest-liked image of each type available for this MBID on fanart.tv."""
    result = {"cdart": None, "albumcover": None}
    url = FANART_ALBUM_URL.format(mbid=mbid)
    params = {"api_key": api_key}

    resp = request_with_retry(url=url, session=session, params=params)
    if resp is None:
        return result
    if resp.status_code == 404:
        return result  # no fanart.tv entry for this release at all
    if resp.status_code != 200:
        print(f"    [fanart.tv] HTTP {resp.status_code}: {resp.text[:150]}")
        return result

    data = resp.json()
    album_data = data.get("albums", {}).get(mbid)
    if not album_data:
        return result

    for art_type in ("cdart", "albumcover"):
        entries = album_data.get(art_type, [])
        if entries:
            best = max(entries, key=lambda x: int(x.get("likes", 0)))
            result[art_type] = best.get("url")

    return result


def extension_from_url(url: str, default: str = ".jpg") -> str:
    suffix = Path(url).suffix.lower()
    return suffix if suffix in (".jpg", ".jpeg", ".png") else default


def download_image(url: str, dest_path: Path, session: requests.Session) -> bool:
    try:
        resp = session.get(url, timeout=20)
        resp.raise_for_status()
    except requests.RequestException as e:
        print(f"    [download] failed: {e}")
        return False

    dest_path.write_bytes(resp.content)
    return True


def main():
    parser = argparse.ArgumentParser(description="Fetch discart for a Kodi music library.")
    parser.add_argument("--library", required=True, help="Path to music library root (contains Artist folders)")
    parser.add_argument("--api-key", required=True, help="Your fanart.tv personal API key")
    parser.add_argument("--dry-run", action="store_true", help="Don't write any files, just report matches")
    parser.add_argument("--overwrite", action="store_true", help="Overwrite existing cdart.png files")
    parser.add_argument("--log", default="discart_fetch_log.csv", help="CSV log file path")
    args = parser.parse_args()

    library_root = Path(args.library)
    if not library_root.is_dir():
        print(f"Library path not found: {library_root}")
        sys.exit(1)

    session = requests.Session()
    session.headers.update({"User-Agent": USER_AGENT})

    log_rows = []
    total = matched = downloaded = skipped = no_match = no_discart = 0

    albums = list(find_album_folders(library_root))
    print(f"Found {len(albums)} album folders under {library_root}\n")

    for artist, album, folder in albums:
        total += 1
        print(f"[{total}/{len(albums)}] {artist} - {album}")

        # Determine which art types are already present
        cdart_path = folder / "cdart.png"
        cover_candidates = list(folder.glob("folder.*"))
        has_cdart = cdart_path.exists()
        has_cover = len(cover_candidates) > 0

        if has_cdart and has_cover and not args.overwrite:
            print("    already has cdart + cover, skipping")
            skipped += 1
            log_rows.append([artist, album, str(folder), "skipped_existing", ""])
            continue

        mbid = musicbrainz_lookup(artist, album, session)
        time.sleep(MB_DELAY_SECONDS)  # respect MusicBrainz rate limit

        if not mbid:
            print("    no MusicBrainz match")
            no_match += 1
            log_rows.append([artist, album, str(folder), "no_mb_match", ""])
            continue

        matched += 1
        art = fanart_get_album_art(mbid, args.api_key, session)

        if not art["cdart"] and not art["albumcover"]:
            print(f"    matched MBID {mbid}, but no art on fanart.tv")
            no_discart += 1
            log_rows.append([artist, album, str(folder), "no_art", mbid])
            continue

        # --- Disc art ---
        if art["cdart"] and (not has_cdart or args.overwrite):
            if args.dry_run:
                print(f"    [DRY RUN] would download cdart: {art['cdart']}")
                log_rows.append([artist, album, str(folder), "dry_run_cdart", art["cdart"]])
            elif download_image(art["cdart"], cdart_path, session):
                print(f"    saved cdart.png ({art['cdart']})")
                downloaded += 1
                log_rows.append([artist, album, str(folder), "downloaded_cdart", art["cdart"]])
            else:
                log_rows.append([artist, album, str(folder), "download_failed_cdart", art["cdart"]])

        # --- Front cover ---
        if art["albumcover"] and (not has_cover or args.overwrite):
            ext = extension_from_url(art["albumcover"])
            cover_path = folder / f"folder{ext}"
            if args.dry_run:
                print(f"    [DRY RUN] would download cover: {art['albumcover']}")
                log_rows.append([artist, album, str(folder), "dry_run_cover", art["albumcover"]])
            elif download_image(art["albumcover"], cover_path, session):
                print(f"    saved {cover_path.name} ({art['albumcover']})")
                downloaded += 1
                log_rows.append([artist, album, str(folder), "downloaded_cover", art["albumcover"]])
            else:
                log_rows.append([artist, album, str(folder), "download_failed_cover", art["albumcover"]])

    # Write CSV log
    log_path = Path(args.log)
    with open(log_path, "w", newline="", encoding="utf-8") as f:
        writer = csv.writer(f)
        writer.writerow(["artist", "album", "folder", "result", "art_url_or_mbid"])
        writer.writerows(log_rows)

    print("\n--- Summary ---")
    print(f"Total albums:        {total}")
    print(f"MusicBrainz matched: {matched}")
    print(f"Images downloaded:   {downloaded}  (cdart + cover combined)")
    print(f"No MB match:         {no_match}")
    print(f"Matched, no art:     {no_discart}")
    print(f"Skipped (existing):  {skipped}")
    print(f"Log written to:      {log_path.resolve()}")


if __name__ == "__main__":
    main()

"""
services/qobuz/metadata.py
===========================
Fetches slim Qobuz metadata and downloads cover images.

Public interface:
    fetch(url, work_dir, track_covers, delay_ms) -> dict

The returned dict (and the metadata.json written to work_dir) has this shape:

    {
        "service":   "qobuz",
        "artist":    "Artist Name",
        "artist_id": 53293,
        "releases": [
            {
                "item_id":    "0060254799881",
                "artist_id":  53293,
                "title":      "Album Title",
                "artist":     "Artist Name",
                "album_url":  "https://play.qobuz.com/album/...",
                "release_type": "album",
                "release_date": "2010-01-01",
                "cover_url":  "https://static.qobuz.com/images/covers/.../_org.jpg",
                "cover_path": "raw/album_0060254799881.jpg",
                "jpg6_url":   null,
                "jpg6_thumb": null,
            }
        ]
    }

Auth:
    Requires QOBUZ_EMAIL and QOBUZ_PASSWORD in .env.
    POSTs to user/login → gets user_auth_token, valid for the session.
    X-App-Id is the public web player app ID (798273057).

Artist input:
    Accepts full play.qobuz.com/artist/{id} URLs or bare numeric artist IDs.
    A non-numeric slug is resolved via catalog/search.

Pagination:
    artist/getReleasesGrid is paginated (limit=50). Fetches all pages via
    has_more flag.

Cover URLs:
    API returns image.large as *_600.jpg. We replace that suffix with _org.jpg
    to get the original full-resolution file (as per Qobuz URL convention).

track_covers:
    Qobuz does not expose per-track art separately — the flag is accepted for
    interface compatibility but is a no-op (all tracks share the album art).
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import time
import random
from pathlib import Path
from typing import Optional
from urllib.parse import urlparse

import requests

logger = logging.getLogger(__name__)

SERVICE   = "qobuz"
APP_ID    = "798273057"
API_BASE  = "https://www.qobuz.com/api.json/0.2"
PAGE_BASE = "https://play.qobuz.com"

# ── HTTP session ──────────────────────────────────────────────────────────────

class _Session:
    UA         = ("Mozilla/5.0 (X11; Linux x86_64; rv:148.0) "
                  "Gecko/20100101 Firefox/148.0")
    TIMEOUT    = 30
    MAX_RETRY  = 3
    RETRY_WAIT = 5

    def __init__(self, delay_ms: str = "1000-3000"):
        lo, hi = self._parse(delay_ms)
        self._lo, self._hi = lo / 1000, hi / 1000
        s = requests.Session()
        s.headers.update({
            "User-Agent": self.UA,
            "X-App-Id":   APP_ID,
            "Origin":     "https://play.qobuz.com",
            "Referer":    "https://play.qobuz.com/",
        })
        self._s = s

    @staticmethod
    def _parse(s: str) -> tuple[float, float]:
        s = str(s).strip()
        if "-" in s:
            try:
                a, b = s.split("-", 1)
                return float(a), float(b)
            except ValueError:
                pass
        try:
            v = float(s)
            return v, v
        except ValueError:
            return 1000.0, 3000.0

    def set_auth(self, token: str) -> None:
        self._s.headers["X-User-Auth-Token"] = token

    def get(self, url: str, **params) -> dict:
        time.sleep(random.uniform(self._lo, self._hi))
        for attempt in range(self.MAX_RETRY + 1):
            try:
                r = self._s.get(url, params=params or None, timeout=self.TIMEOUT)
                if r.status_code == 429:
                    wait = self.RETRY_WAIT * (attempt + 1)
                    logger.warning("429 on %s — waiting %ds", url, wait)
                    time.sleep(wait)
                    continue
                r.raise_for_status()
                return r.json()
            except requests.RequestException as exc:
                if attempt < self.MAX_RETRY:
                    time.sleep(self.RETRY_WAIT * (attempt + 1))
                else:
                    raise

    def download(self, url: str) -> Optional[bytes]:
        time.sleep(random.uniform(self._lo, self._hi))
        for attempt in range(self.MAX_RETRY + 1):
            try:
                r = self._s.get(url, timeout=self.TIMEOUT, stream=True)
                r.raise_for_status()
                return r.content
            except requests.RequestException as exc:
                if attempt < self.MAX_RETRY:
                    time.sleep(self.RETRY_WAIT * (attempt + 1))
                else:
                    logger.warning("Download failed %s: %s", url, exc)
                    return None


# ── Auth ──────────────────────────────────────────────────────────────────────

def _login(session: _Session, email: str, password: str) -> str:
    """POST to user/login and return the user_auth_token."""
    r = session._s.post(
        f"{API_BASE}/user/login",
        data={"email": email, "password": password, "extra": "partner"},
        timeout=session.TIMEOUT,
    )
    r.raise_for_status()
    d = r.json()
    token = d.get("user_auth_token")
    if not token:
        raise RuntimeError(f"Qobuz login failed: {d}")
    session.set_auth(token)
    return token


# ── Artist ID resolution ──────────────────────────────────────────────────────

def _resolve_artist_id(session: _Session, raw: str) -> int:
    """
    Accepts:
      - Full URL: https://play.qobuz.com/artist/53293
      - Bare numeric ID: "53293"
      - Artist name / slug: resolved via catalog/search
    """
    # Full URL
    parsed = urlparse(raw)
    if parsed.scheme:
        m = re.search(r"/artist/(\d+)", parsed.path)
        if m:
            return int(m.group(1))
        raise ValueError(f"Cannot parse artist ID from URL: {raw}")

    # Bare numeric
    if raw.isdigit():
        return int(raw)

    # Slug / name — search and pick top result
    query = raw.replace("-", " ")
    logger.info("Searching Qobuz for artist: %r", query)
    d = session.get(
        f"{API_BASE}/catalog/search",
        query=query,
        type="artists",
        limit=5,
    )
    items = d.get("artists", {}).get("items", [])
    if not items:
        raise RuntimeError(f"No Qobuz artist found for: {raw!r}")
    artist = items[0]
    logger.info("Resolved %r → %s (id=%s)", raw, artist.get("name"), artist.get("id"))
    return int(artist["id"])


# ── Cover URL helpers ─────────────────────────────────────────────────────────

def _org_url(large_url: str) -> str:
    """Replace _600.jpg (or any _NNN.ext) with _org.jpg for full resolution."""
    return re.sub(r"_\d+(\.\w+)$", r"_org\1", large_url)


def _best_cover_url(session: "_Session", large_url: str) -> str:
    """
    Try the _org (original resolution) URL first via a HEAD request.
    Falls back to the _600 URL if _org returns a non-200 or errors out.
    """
    org = _org_url(large_url)
    try:
        r = session._s.head(org, timeout=session.TIMEOUT)
        if r.status_code == 200:
            return org
        logger.debug("_org URL returned %s, falling back to _600: %s", r.status_code, org)
    except Exception as exc:
        logger.debug("_org URL unreachable (%s), falling back to _600: %s", exc, org)
    return large_url


# ── Image download + hash deduplication ──────────────────────────────────────

def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _load_hash_index(work_dir: Path) -> dict[str, str]:
    p = work_dir / "hash_index.json"
    if p.exists():
        try:
            return json.loads(p.read_text())
        except Exception:
            pass
    return {}


def _save_hash_index(work_dir: Path, index: dict) -> None:
    (work_dir / "hash_index.json").write_text(json.dumps(index, indent=2))


def _download(
    session: _Session,
    url: str,
    stem: str,
    raw_dir: Path,
    hash_index: dict[str, str],
) -> tuple[Optional[str], Optional[str]]:
    """Download url, deduplicate by SHA-256. Returns (path relative to work_dir, raw_sha256)."""
    data = session.download(url)
    if data is None:
        return None, None

    digest = _sha256(data)
    if digest in hash_index:
        logger.debug("Duplicate bytes for %s → reusing %s", stem, hash_index[digest])
        return hash_index[digest], digest

    # Determine extension from URL (Qobuz covers are always JPEG)
    ext = "." + url.rsplit(".", 1)[-1].split("?")[0] if "." in url else ".jpg"

    raw_dir.mkdir(parents=True, exist_ok=True)
    dest = raw_dir / f"{stem}{ext}"
    n = 0
    while dest.exists():
        n += 1
        dest = raw_dir / f"{stem}_{n}{ext}"

    dest.write_bytes(data)
    rel = str(Path("raw") / dest.name)
    hash_index[digest] = rel
    return rel, digest


# ── Discography fetch ─────────────────────────────────────────────────────────

def _fetch_all_releases(session: _Session, artist_id: int) -> list[dict]:
    """Paginate artist/getReleasesGrid until has_more is False."""
    items: list[dict] = []
    offset = 0
    limit  = 50
    while True:
        d = session.get(
            f"{API_BASE}/artist/getReleasesGrid",
            artist_id=artist_id,
            release_type="all",
            offset=offset,
            limit=limit,
            sort="release_date_by_priority",
        )
        batch = d.get("items", [])
        items.extend(batch)
        logger.debug("getReleasesGrid offset=%d → %d items (has_more=%s)",
                     offset, len(batch), d.get("has_more"))
        if not d.get("has_more"):
            break
        offset += limit
    return items


# ── Incremental save ──────────────────────────────────────────────────────────

def _save(work_dir: Path, data: dict) -> None:
    path = work_dir / "metadata.json"
    tmp  = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False))
    os.replace(tmp, path)


# ── Public entry point ────────────────────────────────────────────────────────

def fetch(
    url: str,
    work_dir: Path,
    track_covers: bool = False,     # no-op: Qobuz has no separate track art
    delay_ms: str = "1000-3000",
) -> dict:
    """
    Fetch slim metadata for every release by the artist at *url* and download
    cover images.

    Requires QOBUZ_EMAIL and QOBUZ_PASSWORD environment variables.

    work_dir is the service+artist specific directory, e.g.:
        ./work/qobuz/53293/
    """
    email    = os.environ.get("QOBUZ_EMAIL")
    password = os.environ.get("QOBUZ_PASSWORD")
    if not email or not password:
        raise RuntimeError("QOBUZ_EMAIL and QOBUZ_PASSWORD must be set in .env")

    work_dir.mkdir(parents=True, exist_ok=True)
    session    = _Session(delay_ms=delay_ms)
    hash_index = _load_hash_index(work_dir)

    # Auth
    logger.info("Logging in to Qobuz as %s", email)
    _login(session, email, password)

    # Resolve artist
    artist_id = _resolve_artist_id(session, url)
    logger.info("Artist ID: %d", artist_id)

    # Artist name
    artist_page = session.get(f"{API_BASE}/artist/page", artist_id=artist_id)
    artist_name = artist_page.get("name", {}).get("display", "Unknown Artist")
    logger.info("Artist: %s", artist_name)

    # Load existing metadata for resume
    meta_path = work_dir / "metadata.json"
    existing: dict = {}
    if meta_path.exists():
        try:
            existing = json.loads(meta_path.read_text())
        except Exception:
            pass

    releases: list[dict]  = existing.get("releases", [])
    done_ids: set[str]    = {r["item_id"] for r in releases if r.get("item_id")}

    # Fetch full discography list
    raw_releases = _fetch_all_releases(session, artist_id)
    logger.info("Found %d releases in discography", len(raw_releases))

    raw_dir = work_dir / "raw"

    for i, item in enumerate(raw_releases, 1):
        item_id = str(item.get("id", ""))
        if not item_id:
            continue

        if item_id in done_ids:
            print(f"  [{i}/{len(raw_releases)}] Skip (already fetched): {item.get('title')}")
            continue

        title         = item.get("title", "Untitled")
        release_type  = item.get("release_type", "album")
        release_date  = item.get("dates", {}).get("original") or ""
        image_large   = item.get("image", {}).get("large", "")
        cover_url     = _best_cover_url(session, image_large) if image_large else None

        # Build artist string from the full artists array so features are included
        # e.g. ["Foetus", "Simon Steensland"] → "Foetus • Simon Steensland"
        artists_list = item.get("artists") or []
        if artists_list:
            item_artist = " • ".join(
                a["name"] for a in artists_list if a.get("name")
            ) or artist_name
        else:
            item_artist = (
                item.get("artist", {}).get("name", {}).get("display")
                or artist_name
            )

        album_url = f"{PAGE_BASE}/album/{item_id}"

        print(f"  [{i}/{len(raw_releases)}] {title} ({release_date[:4] if release_date else '?'})")

        stem               = f"album_{item_id}"
        cov_path, raw_hash = _download(session, cover_url, stem, raw_dir, hash_index) if cover_url else (None, None)

        record: dict = {
            "item_id":      item_id,
            "artist_id":    artist_id,
            "title":        title,
            "artist":       item_artist,
            "album_url":    album_url,
            "release_type": release_type,
            "release_date": release_date,
            "cover_url":    cover_url,
            "cover_path":   cov_path,
            "raw_hash":     raw_hash,
            "jpg6_url":     None,
            "jpg6_thumb":   None,
            "tracks":       [],   # Qobuz has no per-track art
        }

        releases.append(record)
        done_ids.add(item_id)

        data = {
            "service":   SERVICE,
            "artist":    artist_name,
            "artist_id": artist_id,
            "releases":  releases,
        }
        _save(work_dir, data)
        _save_hash_index(work_dir, hash_index)

    return {
        "service":   SERVICE,
        "artist":    artist_name,
        "artist_id": artist_id,
        "releases":  releases,
    }

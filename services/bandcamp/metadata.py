"""
services/bandcamp/metadata.py
==============================
Fetches slim Bandcamp metadata and downloads cover images.

Public interface:
    fetch(url, work_dir, track_covers, delay_ms) -> dict

The returned dict (and the metadata.json written to work_dir) has this shape:

    {
        "service":  "bandcamp",
        "artist":   "Artist Name",
        "band_id":  12345,
        "releases": [
            {
                "item_id":    111,
                "band_id":    12345,
                "art_id":     222,
                "title":      "Album Title",
                "artist":     "Artist Name",
                "album_url":  "https://...",
                "cover_url":  "https://...f_0.jpg",
                "cover_path": "raw/album_111.jpg",   # relative to work_dir
                "jpg6_url":   null,                   # filled by upload stage
                "jpg6_thumb": null,
                "tracks": [                           # only when --track-covers
                    {
                        "track_id":   333,
                        "title":      "Track Title",
                        "track_url":  "https://...",
                        "art_id":     444,            # differs from album art_id
                        "cover_url":  "https://...",
                        "cover_path": "raw/track_333.jpg",
                        "jpg6_url":   null,
                        "jpg6_thumb": null
                    }
                ]
            }
        ]
    }

Deduplication:
    hash_index.json in work_dir maps SHA-256 → relative path.
    If the same bytes arrive under a different ID, the existing path is reused
    and no new file is written.

Resuming:
    metadata.json is written after every album. Re-running skips albums whose
    item_id or album_url is already present.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import random
import re
import time
from pathlib import Path
from typing import Optional
from urllib.parse import urljoin, urlparse, urlunparse, parse_qs

import bs4
import demjson3
import requests
from requests.adapters import HTTPAdapter
from urllib3.util import create_urllib3_context

logger = logging.getLogger(__name__)

SERVICE = "bandcamp"


# ── SSL adapter ───────────────────────────────────────────────────────────────
# Bandcamp requires specific cipher suites; without this some environments
# fail the TLS handshake.

class _SSLAdapter(HTTPAdapter):
    def __init__(self, ssl_context=None, **kwargs):
        self.ssl_context = ssl_context
        super().__init__(**kwargs)

    def init_poolmanager(self, *args, **kwargs):
        kwargs["ssl_context"] = self.ssl_context
        return super().init_poolmanager(*args, **kwargs)

    def proxy_manager_for(self, *args, **kwargs):
        kwargs["ssl_context"] = self.ssl_context
        return super().proxy_manager_for(*args, **kwargs)


# ── HTTP session with delay + retry ──────────────────────────────────────────

class _Session:
    UA      = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
               "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36")
    TIMEOUT    = 30
    MAX_RETRY  = 3
    RETRY_WAIT = 5   # seconds × attempt number

    def __init__(self, delay_ms: str = "1000-3000"):
        lo, hi = self._parse(delay_ms)
        self._lo, self._hi = lo, hi

        ctx = create_urllib3_context()
        ctx.load_default_certs()
        ctx.set_ciphers(":".join([
            "ECDHE+AESGCM", "ECDHE+CHACHA20", "DHE+AESGCM", "DHE+CHACHA20",
            "ECDH+AESGCM", "DH+AESGCM", "ECDH+AES", "DH+AES",
            "RSA+AESGCM", "RSA+AES", "!aNULL", "!eNULL", "!MD5", "!DSS", "!AESCCM",
        ]))
        s = requests.Session()
        s.mount("https://", _SSLAdapter(ssl_context=ctx))
        s.headers["User-Agent"] = self.UA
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

    def get(self, url: str, stream: bool = False) -> requests.Response:
        time.sleep(random.uniform(self._lo, self._hi) / 1000)
        for attempt in range(self.MAX_RETRY + 1):
            try:
                r = self._s.get(url, timeout=self.TIMEOUT, stream=stream)
                if r.status_code == 429:
                    wait = self.RETRY_WAIT * (attempt + 1)
                    logger.warning("429 on %s — waiting %ds", url, wait)
                    time.sleep(wait)
                    continue
                r.raise_for_status()
                return r
            except requests.RequestException as exc:
                if attempt < self.MAX_RETRY:
                    time.sleep(self.RETRY_WAIT * (attempt + 1))
                else:
                    raise
        raise requests.RequestException(f"Failed after retries: {url}")


# ── Page parsing ──────────────────────────────────────────────────────────────

def _soup(html: str) -> bs4.BeautifulSoup:
    try:
        return bs4.BeautifulSoup(html, "lxml")
    except bs4.FeatureNotFound:
        return bs4.BeautifulSoup(html, "html.parser")


def _merge_json(soup: bs4.BeautifulSoup) -> dict:
    blobs: list[str] = []
    div = soup.find("div", {"id": "pagedata"})
    if div and div.get("data-blob"):
        blobs.append(div["data-blob"])
    ld = soup.find("script", {"type": "application/ld+json"})
    if ld and ld.string:
        blobs.append(ld.string)
    for script in soup.find_all("script"):
        if script.has_attr("data-tralbum"):
            blobs.append(script["data-tralbum"])

    out: dict = {}
    for blob in blobs:
        try:
            out.update(json.loads(blob))
        except json.JSONDecodeError:
            try:
                out.update(demjson3.decode(blob))
            except Exception:
                pass
    return out


def _band_id(soup: bs4.BeautifulSoup, pj: dict) -> Optional[int]:
    # 1. tralbum blob
    bid = pj.get("current", {}).get("band_id")
    if bid:
        return int(bid)
    # 2. pagedata #id / lo_querystr
    div = soup.find("div", {"id": "pagedata"})
    if div:
        try:
            blob = json.loads(div.get("data-blob", "{}"))
        except json.JSONDecodeError:
            blob = {}
        if blob.get("id"):
            return int(blob["id"])
        m = re.search(r"band_id=(\d+)", blob.get("lo_querystr", "") or "")
        if m:
            return int(m.group(1))
    # 3. data-band attr
    tag = soup.find(attrs={"data-band": True})
    if tag:
        try:
            import html as _h
            d = json.loads(_h.unescape(tag["data-band"]))
            if d.get("id"):
                return int(d["id"])
        except Exception:
            pass
    return None


def _page_name(soup: bs4.BeautifulSoup) -> Optional[str]:
    """Extract the band/label page name (not the release artist)."""
    # data-band attribute has a "name" field
    tag = soup.find(attrs={"data-band": True})
    if tag:
        try:
            import html as _h
            d = json.loads(_h.unescape(tag["data-band"]))
            if d.get("name"):
                return d["name"]
        except Exception:
            pass
    # <title> on artist pages is typically "band name | music and merch..."
    title_tag = soup.find("title")
    if title_tag and title_tag.string:
        # Strip the " | music and merch..." suffix Bandcamp adds
        name = title_tag.string.split(" | ")[0].strip()
        if name:
            return name
    return None


def _cover_url(soup: bs4.BeautifulSoup) -> Optional[str]:
    try:
        link = soup.find(id="tralbumArt").find("a")
        if link and link.get("href"):
            href = link["href"]
            base, ext = href.rsplit(".", 1)
            parts = base.rsplit("_", 1)
            if len(parts) == 2 and parts[1].isdigit():
                return f"{parts[0]}_0.{ext}"
            return href
    except (AttributeError, IndexError, ValueError):
        pass
    return None


def _clean_url(url: str) -> str:
    p = urlparse(url)
    label = parse_qs(p.query).get("label")
    return p._replace(query=f"label={label[0]}" if label else "", fragment="").geturl()


def _is_artist_page(url: str) -> bool:
    return urlparse(url).path in ("", "/", "/music", "/music/")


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


_MIME_TO_EXT = {
    "image/jpeg":    ".jpg",
    "image/png":     ".png",
    "image/webp":    ".webp",
    "image/gif":     ".gif",
    "image/bmp":     ".bmp",
    "image/tiff":    ".tiff",
    "image/avif":    ".avif",
}


def _ext_from_mime(content_type: str) -> str:
    """Return a file extension for a Content-Type value, e.g. 'image/png' → '.png'."""
    mime = content_type.split(";")[0].strip().lower()
    return _MIME_TO_EXT.get(mime, "")


def _strip_ext(url: str) -> str:
    """
    Strip the forced .jpg extension Bandcamp appends to all cover URLs.
    The actual format is determined at download time from the Content-Type header.
    """
    return re.sub(r"\.jpg$", "", url, flags=re.IGNORECASE)


def _download(
    session: _Session,
    url: str,
    stem: str,
    raw_dir: Path,
    hash_index: dict[str, str],
) -> tuple[Optional[str], Optional[str]]:
    """
    Download *url*, deduplicate by SHA-256.
    Extension is resolved from the Content-Type response header — never from
    the URL, because Bandcamp forces .jpg in all URLs regardless of actual format.
    Returns (path relative to work_dir, raw_sha256).
    """
    try:
        resp = session.get(url)
        data = resp.content
        ext  = _ext_from_mime(resp.headers.get("Content-Type", ""))
    except Exception as exc:
        logger.warning("Download failed %s: %s", url, exc)
        return None, None

    digest = _sha256(data)
    if digest in hash_index:
        logger.debug("Duplicate bytes for %s → reusing %s", stem, hash_index[digest])
        return hash_index[digest], digest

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


# ── Album discovery ───────────────────────────────────────────────────────────

def _discover(session: _Session, artist_url: str) -> list[str]:
    p = urlparse(artist_url)
    music_url = (
        artist_url if p.path not in ("", "/")
        else urlunparse(p._replace(path="/music"))
    )
    resp = session.get(music_url)
    s = _soup(resp.text)

    final_path = urlparse(resp.url).path
    if any(final_path.startswith(x) for x in ("/album/", "/track/")):
        return [resp.url]

    urls: set[str] = set()
    grid = s.find("ol", {"id": "music-grid"})
    if not grid:
        return []

    if "data-client-items" in grid.attrs:
        try:
            for item in json.loads(grid["data-client-items"]):
                if "page_url" in item:
                    urls.add(urljoin(music_url, item["page_url"]))
        except (json.JSONDecodeError, TypeError):
            pass

    for a in grid.select("li.music-grid-item a"):
        href = a.get("href")
        if href:
            urls.add(urljoin(music_url, href))

    return sorted(urls)


# ── Track cover fetching (separated so it can run on already-parsed records) ──

def _fetch_track_covers(
    session: _Session,
    record: dict,
    page_json: dict,
    work_dir: Path,
    hash_index: dict[str, str],
) -> None:
    """
    Fetch individual track pages for *record* and append any tracks whose
    art_id differs from the album's. Updates *record* in-place.
    Sets record["track_covers_fetched"] = True when done, regardless of
    whether any unique track art was found.
    """
    art_id  = record.get("art_id")
    clean   = record["album_url"]
    raw_dir = work_dir / "raw"

    for track in page_json.get("trackinfo", []):
        t_link  = track.get("title_link")
        if not t_link:
            continue
        t_url   = urljoin(clean, t_link)
        t_id    = track.get("id")
        t_title = track.get("title", "Untitled")

        # Skip tracks we already have
        if any(t.get("track_id") == t_id for t in record["tracks"]):
            continue

        try:
            tr       = session.get(t_url)
            ts       = _soup(tr.text)
            tj       = _merge_json(ts)
            t_art_id = tj.get("art_id")
            t_cov_url = _strip_ext(_cover_url(ts)) if _cover_url(ts) else None
        except Exception as exc:
            logger.warning("Track page fetch failed '%s': %s", t_title, exc)
            continue

        if not t_art_id or t_art_id == art_id:
            continue

        t_stem = f"track_{t_id}" if t_id else re.sub(r"\W+", "_", t_title)[:60]
        t_path, t_raw_hash = _download(session, t_cov_url, t_stem, raw_dir, hash_index) if t_cov_url else (None, None)

        record["tracks"].append({
            "track_id":   t_id,
            "title":      t_title,
            "track_url":  t_url,
            "art_id":     t_art_id,
            "cover_url":  t_cov_url,
            "cover_path": t_path,
            "raw_hash":   t_raw_hash,
            "jpg6_url":   None,
            "jpg6_thumb": None,
        })

    record["track_covers_fetched"] = True


# ── Single album parsing ──────────────────────────────────────────────────────

def _parse_album(
    session: _Session,
    url: str,
    work_dir: Path,
    hash_index: dict[str, str],
    track_covers: bool,
) -> Optional[dict]:
    try:
        resp = session.get(url)
    except Exception as exc:
        logger.error("Fetch failed %s: %s", url, exc)
        return None

    s  = _soup(resp.text)
    pj = _merge_json(s)

    item_id   = pj.get("current", {}).get("id")
    art_id    = pj.get("art_id")
    title     = pj.get("current", {}).get("title") or "Untitled"
    artist    = pj.get("artist", "Unknown Artist")
    band_id   = _band_id(s, pj)
    cov_url   = _strip_ext(_cover_url(s)) if _cover_url(s) else None
    clean     = _clean_url(url)
    raw_dir   = work_dir / "raw"

    stem = f"album_{item_id}" if item_id else re.sub(r"\W+", "_", title)[:60]
    cov_path, raw_hash = _download(session, cov_url, stem, raw_dir, hash_index) if cov_url else (None, None)

    record: dict = {
        "item_id":             item_id,
        "band_id":             band_id,
        "art_id":              art_id,
        "title":               title,
        "artist":              artist,
        "album_url":           clean,
        "cover_url":           cov_url,
        "cover_path":          cov_path,
        "raw_hash":            raw_hash,
        "jpg6_url":            None,
        "jpg6_thumb":          None,
        "track_covers_fetched": False,
        "tracks":              [],
    }

    if not track_covers:
        return record

    _fetch_track_covers(session, record, pj, work_dir, hash_index)
    return record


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
    track_covers: bool = False,
    delay_ms: str = "1000-3000",
) -> dict:
    """
    Fetch slim metadata for every release at *url* and download cover images.

    work_dir is the service+artist specific directory, e.g.:
        ./work/bandcamp/artist-name.bandcamp.com/

    Returns the metadata dict (also written incrementally to work_dir/metadata.json).
    """
    work_dir.mkdir(parents=True, exist_ok=True)
    session    = _Session(delay_ms=delay_ms)
    hash_index = _load_hash_index(work_dir)

    # Load existing metadata for resume support
    meta_path = work_dir / "metadata.json"
    existing: dict = {}
    if meta_path.exists():
        try:
            existing = json.loads(meta_path.read_text())
        except Exception:
            pass

    releases: list[dict] = existing.get("releases", [])
    done_ids:  set = {r["item_id"] for r in releases if r.get("item_id")}
    done_urls: set = {r["album_url"] for r in releases}

    album_urls = _discover(session, url) if _is_artist_page(url) else [url]
    if not album_urls:
        raise RuntimeError(f"No album URLs found at {url}")

    # Determine page name + band_id from the artist/label page itself.
    # We fetch the root URL (not an album) so we get the page name, not a release artist.
    r_page  = session.get(url)
    s_page  = _soup(r_page.text)
    pj_page = _merge_json(s_page)
    artist  = _page_name(s_page) or pj_page.get("artist", "Unknown Artist")
    band_id = _band_id(s_page, pj_page)

    for i, album_url in enumerate(album_urls, 1):
        clean = _clean_url(album_url)

        existing_record = next((r for r in releases if r.get("album_url") == clean), None)

        # Case 1: never seen before — full parse
        if existing_record is None:
            print(f"  [{i}/{len(album_urls)}] {clean}")
            record = _parse_album(session, album_url, work_dir, hash_index, track_covers)
            if record is None:
                print("    ✗ Failed, skipping.")
                continue
            if record.get("item_id") in done_ids:
                print(f"    → Duplicate item_id, skipping.")
                continue
            releases.append(record)
            if record.get("item_id"):
                done_ids.add(record["item_id"])

        # Case 2: already fetched, but track covers weren't — upgrade if requested
        elif track_covers and not existing_record.get("track_covers_fetched"):
            print(f"  [{i}/{len(album_urls)}] Fetching track covers: {clean}")
            try:
                resp = session.get(album_url)
                pj   = _merge_json(_soup(resp.text))
                _fetch_track_covers(session, existing_record, pj, work_dir, hash_index)
                n = len(existing_record["tracks"])
                print(f"    → {n} unique track cover(s) found")
            except Exception as exc:
                logger.error("Track cover upgrade failed for %s: %s", clean, exc)
                continue

        # Case 3: fully up to date — skip
        else:
            print(f"  [{i}/{len(album_urls)}] Skip (already fetched): {clean}")
            continue

        data = {"service": SERVICE, "artist": artist, "band_id": band_id, "releases": releases}
        _save(work_dir, data)
        _save_hash_index(work_dir, hash_index)

    return {"service": SERVICE, "artist": artist, "band_id": band_id, "releases": releases}

"""
pipeline/upload.py
==================
Service-agnostic. Uploads compressed images to jpg6.su via session simulation
(no API key — Chevereto form POST), then deletes both raw and compressed files.

upload_all(metadata, work_dir, username, password, delay) -> dict
    Uploads every compressed_path not yet having a jpg6_url.
    Deduplicates by SHA-256 at upload time: same bytes → reuse existing URL.
    Deletes raw + compressed files after successful upload.
    Updates metadata in-place, returns it.

Login flow:
    1. GET /login  → scrape auth_token (CSRF) from the HTML form
    2. POST /login → send credentials, receive session cookie
    3. Per upload:
         GET /     → scrape a fresh auth_token bound to the session
         POST /json → multipart upload
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import time
from pathlib import Path

import requests
from bs4 import BeautifulSoup

logger = logging.getLogger(__name__)

BASE      = "https://jpg6.su"
LOGIN_URL = f"{BASE}/login"
POST_URL  = f"{BASE}/json"
TIMEOUT   = 60

_HDR = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
    ),
    "Referer": BASE,
}


def _auth_token(session: requests.Session, url: str) -> str:
    resp = session.get(url, headers=_HDR, timeout=TIMEOUT)
    resp.raise_for_status()
    soup = BeautifulSoup(resp.text, "html.parser")
    tag = soup.find("input", {"name": "auth_token"})
    if tag and tag.get("value"):
        return tag["value"]
    m = re.search(r'auth_token["\s]*[:=]["\s]*([a-f0-9]{40,})', resp.text)
    if m:
        return m.group(1)
    raise RuntimeError(
        "auth_token not found — jpg6.su layout may have changed. "
        "Inspect the login form HTML to find the correct field name."
    )


def _login(username: str, password: str) -> requests.Session:
    session = requests.Session()
    token   = _auth_token(session, LOGIN_URL)
    resp    = session.post(
        LOGIN_URL,
        data={"auth_token": token, "login-subject": username,
              "password": password, "keep-login": "1"},
        headers=_HDR,
        allow_redirects=True,
        timeout=TIMEOUT,
    )
    resp.raise_for_status()
    if username.lower() not in resp.text.lower() and "logout" not in resp.text.lower():
        raise RuntimeError("Login failed — check JPG6_USERNAME and JPG6_PASSWORD in .env")
    logger.info("Logged into jpg6.su as %s", username)
    return session


def _upload_file(
    session: requests.Session,
    path: Path,
    jpg6_index: dict[str, dict],
) -> dict:
    """Upload *path*, return {"url": ..., "thumb": ...}. Deduplicates by SHA-256."""
    data   = path.read_bytes()
    digest = hashlib.sha256(data).hexdigest()
    if digest in jpg6_index:
        logger.debug("Already uploaded (hash match): %s", path.name)
        return jpg6_index[digest]

    token = _auth_token(session, BASE)
    resp  = session.post(
        POST_URL,
        data={"auth_token": token, "action": "upload", "type": "file", "format": "json"},
        files={"source": (path.name, data, "image/jpeg")},
        headers={k: v for k, v in _HDR.items() if k != "Content-Type"},
        timeout=TIMEOUT,
    )
    if resp.status_code != 200:
        raise RuntimeError(f"HTTP {resp.status_code}: {resp.text[:200]}")
    try:
        body = resp.json()
    except json.JSONDecodeError:
        raise RuntimeError(f"Non-JSON response: {resp.text[:200]}")
    if body.get("status_code") != 200:
        msg = body.get("error", {})
        raise RuntimeError(f"Upload error: {msg.get('message', msg) if isinstance(msg, dict) else msg}")

    img    = body["image"]
    result = {"url": img["url"], "thumb": img["thumb"]["url"]}
    jpg6_index[digest] = result
    return result


def _delete(work_dir: Path, *rel_paths: str | None) -> None:
    """Delete files by path relative to work_dir. Silently ignores missing files."""
    for rel in rel_paths:
        if not rel:
            continue
        p = work_dir / rel
        try:
            p.unlink(missing_ok=True)
        except Exception as exc:
            logger.warning("Could not delete %s: %s", p, exc)


def upload_all(
    metadata: dict,
    work_dir: Path,
    username: str,
    password: str,
    delay: float = 2.0,
) -> dict:
    """
    Upload every compressed image that doesn't yet have a jpg6_url.
    Deduplicates within a run by compressed SHA-256 (via _upload_file).
    Deduplicates across runs by raw SHA-256 stored on each entry.
    Deletes raw + compressed files after successful upload.
    Returns updated metadata.
    """
    index_path = work_dir / "jpg6_hash_index.json"
    jpg6_index: dict[str, dict] = {}
    if index_path.exists():
        try:
            jpg6_index = json.loads(index_path.read_text())
        except Exception:
            pass

    # Flatten all entries
    all_entries: list[dict] = []
    for release in metadata.get("releases", []):
        all_entries.append(release)
        for track in release.get("tracks", []):
            all_entries.append(track)

    # ── Reconcile already-uploaded entries ────────────────────────────────────
    # If metadata.json was deleted and rebuilt, entries will have cover_path and
    # raw_hash set but no jpg6_url, even though the image was already uploaded.
    # jpg6_hash_index.json is keyed by raw_sha256 (for entries processed with
    # this code) so we can recover the URL directly from raw_hash with no
    # downloads or uploads needed.
    #
    # For entries predating this change (no raw_hash on the entry), we fall back
    # to a filename stem-prefix match: jpg6.su preserves the upload filename as
    # a prefix in the generated URL (e.g. "album_abc.jpg" → ".../album_abc{hex}.jpg").
    stem_to_result: dict[str, dict] = {}
    for result in jpg6_index.values():
        url_stem = result["url"].rsplit("/", 1)[-1].rsplit(".", 1)[0]
        stem_to_result[url_stem] = result

    reconciled = 0
    jpg6_index_dirty = False
    for entry in all_entries:
        if entry.get("jpg6_url") or not entry.get("cover_path"):
            continue

        raw_hash = entry.get("raw_hash")
        result   = jpg6_index.get(raw_hash) if raw_hash else None

        # Stem-prefix fallback for entries without raw_hash (old data)
        if result is None:
            cover_stem = Path(entry["cover_path"]).stem
            result = next(
                (v for stem, v in stem_to_result.items() if stem.startswith(cover_stem)),
                None,
            )
            if result and raw_hash:
                jpg6_index[raw_hash] = result
                jpg6_index_dirty = True

        if result:
            entry["jpg6_url"]        = result["url"]
            entry["jpg6_thumb"]      = result["thumb"]
            entry["cover_path"]      = None
            entry["compressed_path"] = None
            reconciled += 1

    if jpg6_index_dirty:
        index_path.write_text(json.dumps(jpg6_index, indent=2))
    if reconciled:
        logger.info(
            "Reconciled %d entr%s from hash index (no upload needed)",
            reconciled, "y" if reconciled == 1 else "ies",
        )

    # Skip login entirely if everything is already reconciled
    if not any(not e.get("jpg6_url") and e.get("compressed_path") for e in all_entries):
        return metadata

    session = _login(username, password)

    # ── Group entries by compressed_path ─────────────────────────────────────
    # Hash dedup during fetch means multiple entries can share the same physical
    # file (e.g. two editions with identical art). Group them so we upload the
    # file exactly once and stamp all sharing entries with the same jpg6 URLs.
    from collections import defaultdict
    by_comp: dict[str, list[dict]] = defaultdict(list)
    for entry in all_entries:
        comp = entry.get("compressed_path")
        if comp and not entry.get("jpg6_url"):
            by_comp[comp].append(entry)

    # ── Upload once per unique file, propagate to all sharers ────────────────
    for comp, entries in by_comp.items():
        full = work_dir / comp
        if not full.exists():
            logger.warning("Compressed file missing: %s", full)
            continue
        try:
            result = _upload_file(session, full, jpg6_index)
            # Also index by raw_hash so future reruns reconcile directly
            for entry in entries:
                if entry.get("raw_hash"):
                    jpg6_index[entry["raw_hash"]] = result
            index_path.write_text(json.dumps(jpg6_index, indent=2))
            for entry in entries:
                entry["jpg6_url"]        = result["url"]
                entry["jpg6_thumb"]      = result["thumb"]
            _delete(work_dir, entries[0].get("cover_path"), comp)
            for entry in entries:
                entry["cover_path"]      = None
                entry["compressed_path"] = None
            if delay:
                time.sleep(delay)
        except Exception as exc:
            logger.error("Upload failed %s: %s", full.name, exc)

    # ── Label duplicates by matching jpg6_url ────────────────────────────────
    # After all uploads, any two entries sharing a jpg6_url are duplicates of
    # the same image. The first occurrence (by list order) is canonical; the
    # rest get cover_path = "Duplicate of <canonical title>".
    # This works on both fresh runs and reruns — it only depends on jpg6_url.
    jpg6_to_canonical_title: dict[str, str] = {}
    for entry in all_entries:
        url = entry.get("jpg6_url")
        if not url:
            continue
        if url not in jpg6_to_canonical_title:
            jpg6_to_canonical_title[url] = entry.get("title", "")
        else:
            entry["cover_path"] = "Duplicate of " + jpg6_to_canonical_title[url]

    # Clean up raw/ and compressed/ directories if now empty
    for d in (work_dir / "raw", work_dir / "compressed"):
        if d.exists():
            try:
                d.rmdir()   # only removes if empty
            except OSError:
                pass

    return metadata

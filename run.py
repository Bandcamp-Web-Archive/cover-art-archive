#!/usr/bin/env python3
"""
run.py
======
Single entry point for the cover art archiver.

Usage:
    python run.py bandcamp https://artist.bandcamp.com
    python run.py bandcamp artist-slug
    python run.py bandcamp https://artist.bandcamp.com another-slug https://other.bandcamp.com --track-covers
    python run.py qobuz https://play.qobuz.com/artist/53293
    python run.py qobuz 53293

Reads credentials and paths from .env (copy .env.example → .env first).

Pipeline:
    [1/4] fetch     services/<service>/metadata.py
                    → scrapes metadata, downloads covers to work/<service>/<slug>/raw/
    [2/4] compress  pipeline/compress.py
                    → raw images → compressed JPEGs in work/<service>/<slug>/compressed/
    [3/4] upload    pipeline/upload.py
                    → uploads to jpg6.su, then deletes raw + compressed files
    [4/4] generate  pipeline/generate.py
                    → scans all work/*/metadata.json → writes ../covers/data.json

Progress is saved to work/<service>/<slug>/metadata.json after every album,
so interrupted runs resume from where they left off.
"""

import argparse
import importlib
import json
import logging
import os
import sys
from pathlib import Path
from urllib.parse import urlparse

from dotenv import load_dotenv

from pipeline import compress, generate, upload


SERVICES = {
    "bandcamp": "services.bandcamp.metadata",
    "qobuz":    "services.qobuz.metadata",
    # "spotify": "services.spotify.metadata",   # uncomment when implemented
}


def main() -> None:
    load_dotenv()

    parser = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "service",
        choices=list(SERVICES),
        help="Which service to archive from.",
    )
    parser.add_argument(
        "urls",
        nargs="+",
        metavar="url",
        help=(
            "One or more artist page URLs or Bandcamp slugs. "
            "A bare slug like 'some-artist' is expanded to "
            "'https://some-artist.bandcamp.com'."
        ),
    )
    parser.add_argument(
        "--track-covers",
        action="store_true",
        help="Also archive unique per-track covers (fetches each track page — slower).",
    )
    parser.add_argument(
        "--skip-fetch",
        action="store_true",
        help="Skip fetch/download stage and use existing metadata.json.",
    )
    parser.add_argument(
        "--skip-upload",
        action="store_true",
        help="Skip upload stage (for testing compress/generate output).",
    )
    parser.add_argument(
        "--debug",
        action="store_true",
        help="Enable verbose debug logging.",
    )
    args = parser.parse_args()

    logging.basicConfig(
        level=logging.DEBUG if args.debug else logging.INFO,
        format="%(asctime)s  %(levelname)-8s  %(name)s  %(message)s",
        datefmt="%H:%M:%S",
    )

    # ── Config from .env ──────────────────────────────────────────────────────
    jpg6_user  = os.getenv("JPG6_USERNAME")
    jpg6_pass  = os.getenv("JPG6_PASSWORD")
    pages_dir  = os.getenv("PAGES_DIR")
    delay      = float(os.getenv("UPLOAD_DELAY_SECONDS", "2"))
    delay_ms   = os.getenv("REQUEST_DELAY_MS", "1000-3000")

    missing = [k for k, v in {
        "JPG6_USERNAME": jpg6_user,
        "JPG6_PASSWORD": jpg6_pass,
        "PAGES_DIR":     pages_dir,
    }.items() if not v]
    if missing:
        print(f"Error: missing .env values: {', '.join(missing)}")
        print("Copy .env.example to .env and fill in your values.")
        sys.exit(1)

    def _normalize_url(raw: str, service: str) -> str:
        """
        For bandcamp: expand a bare slug to a full URL.
        For qobuz: pass through — bare IDs and full URLs are both valid.
        For other services: pass through unchanged.
        """
        if raw.startswith("http://") or raw.startswith("https://"):
            return raw
        if service == "bandcamp":
            slug = raw.rstrip("/").removesuffix(".bandcamp.com")
            return f"https://{slug}.bandcamp.com"
        return raw  # qobuz accepts bare numeric IDs / slugs natively

    urls = [_normalize_url(u, args.service) for u in args.urls]

    failed: list[str] = []

    for url in urls:
        slug     = urlparse(url).hostname or url
        work_dir = Path("work") / args.service / slug
        meta_path = work_dir / "metadata.json"

        print(f"\n{'='*60}")
        print(f"Artist: {url}")
        print(f"{'='*60}")

        # ── Stage 1: Fetch ────────────────────────────────────────────────────
        if args.skip_fetch and meta_path.exists():
            print(f"\n[1/4] Fetch — skipped (using {meta_path})")
            metadata = json.loads(meta_path.read_text())
        else:
            print(f"\n[1/4] Fetching from {args.service}: {url}")
            service_mod = importlib.import_module(SERVICES[args.service])
            try:
                metadata = service_mod.fetch(
                    url=url,
                    work_dir=work_dir,
                    track_covers=args.track_covers,
                    delay_ms=delay_ms,
                )
            except Exception as exc:
                print(f"      ✗ Fetch failed: {exc}")
                failed.append(url)
                continue
            print(f"      {len(metadata['releases'])} release(s) fetched")

        # ── Stage 2: Compress ─────────────────────────────────────────────────
        print(f"\n[2/4] Compressing…")
        metadata = compress.compress_all(metadata, work_dir)
        _save(metadata, meta_path)

        # ── Stage 3: Upload ───────────────────────────────────────────────────
        if args.skip_upload:
            print(f"\n[3/4] Upload — skipped")
        else:
            print(f"\n[3/4] Uploading to jpg6.su…")
            metadata = upload.upload_all(
                metadata=metadata,
                work_dir=work_dir,
                username=jpg6_user,
                password=jpg6_pass,
                delay=delay,
            )
            _save(metadata, meta_path)
            n = sum(1 for r in metadata["releases"] if r.get("jpg6_url"))
            print(f"      {n}/{len(metadata['releases'])} covers uploaded")

    # ── Stage 4: Generate (once, after all artists) ───────────────────────────
    print(f"\n{'='*60}")
    print(f"\n[4/4] Generating data.json…")
    generate.generate(
        work_root=Path("work"),
        pages_dir=Path(pages_dir),
    )

    if failed:
        print(f"\n⚠  {len(failed)} artist(s) failed:")
        for f in failed:
            print(f"   • {f}")

    print(f"""
Done.

Commit the updated data.json to your pages repo:

    cd {pages_dir}
    git add data.json
    git commit -m "Update gallery"
    git push
""")


def _save(data: dict, path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False))
    os.replace(tmp, path)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\nInterrupted.")
        sys.exit(130)

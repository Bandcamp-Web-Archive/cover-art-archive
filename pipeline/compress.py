"""
pipeline/compress.py
====================
Service-agnostic. Converts raw downloaded images to compressed JPEGs
under the jpg6.su 15 MB limit.

compress_all(metadata, work_dir) -> dict
    Reads cover_path / tracks[*].cover_path from metadata,
    compresses each file into work_dir/compressed/,
    adds compressed_path and compressed_hash keys to each entry,
    returns the updated metadata dict.
"""

from __future__ import annotations

import hashlib
import io
import logging
from pathlib import Path

from PIL import Image

logger = logging.getLogger(__name__)

MAX_BYTES     = 14 * 1024 * 1024
QUALITY_START = 92
QUALITY_MIN   = 55
QUALITY_STEP  = 4
RESIZE_STEPS  = [0.75, 0.50, 0.25]


def _to_rgb(img: Image.Image) -> Image.Image:
    if img.mode in ("RGBA", "LA", "PA"):
        bg = Image.new("RGB", img.size, (255, 255, 255))
        if img.mode == "PA":
            img = img.convert("RGBA")
        bg.paste(img, mask=img.split()[-1])
        return bg
    if img.mode == "P":
        return img.convert("RGB")
    if img.mode != "RGB":
        return img.convert("RGB")
    return img


def _encode(img: Image.Image, quality: int) -> bytes:
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=quality, optimize=True, progressive=True)
    return buf.getvalue()


def compress_file(src: Path, dest: Path) -> None:
    if dest.exists():
        return
    img = _to_rgb(Image.open(src))
    for q in range(QUALITY_START, QUALITY_MIN - 1, -QUALITY_STEP):
        data = _encode(img, q)
        if len(data) <= MAX_BYTES:
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(data)
            logger.debug("%s q=%d → %.2f MB", src.name, q, len(data) / 1024 / 1024)
            return
    for scale in RESIZE_STEPS:
        resized = img.resize((max(1, int(img.width * scale)), max(1, int(img.height * scale))), Image.LANCZOS)
        data = _encode(resized, QUALITY_MIN)
        if len(data) <= MAX_BYTES:
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(data)
            logger.debug("%s scale=%.0f%% q=%d → %.2f MB", src.name, scale * 100, QUALITY_MIN, len(data) / 1024 / 1024)
            return
    raise ValueError(f"Cannot compress '{src.name}' below 15 MB.")


def compress_all(metadata: dict, work_dir: Path) -> dict:
    comp_dir = work_dir / "compressed"

    def _do(rel: str | None) -> tuple[str | None, str | None]:
        if not rel:
            return None, None
        src = work_dir / rel
        if not src.exists():
            logger.warning("Raw file missing: %s", src)
            return None, None
        dest = comp_dir / src.name
        try:
            compress_file(src, dest)
            comp_hash = hashlib.sha256(dest.read_bytes()).hexdigest()
            return str(Path("compressed") / dest.name), comp_hash
        except Exception as exc:
            logger.error("Compress failed %s: %s", src.name, exc)
            return None, None

    for release in metadata.get("releases", []):
        if release.get("jpg6_url"):
            continue  # already uploaded, raw file may be gone — nothing to compress
        release["compressed_path"], release["compressed_hash"] = _do(release.get("cover_path"))
        for track in release.get("tracks", []):
            if track.get("jpg6_url"):
                continue
            track["compressed_path"], track["compressed_hash"] = _do(track.get("cover_path"))

    return metadata

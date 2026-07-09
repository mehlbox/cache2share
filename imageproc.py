"""Pure image/fingerprint helpers shared by the Flask app and the standalone
remote preview worker.

This module deliberately depends on **stdlib + Pillow + config only** — no
flask, db, helperfunctions, or auth imports. That keeps it importable on a
remote host that has no database or Flask stack, and guarantees the app and the
worker produce byte-identical preview variants (given the same Pillow version).

All tunable values come from ``config`` so there is a single source of truth.
"""
import hashlib
import io
import os
from datetime import datetime
from typing import Optional

from PIL import Image, ImageOps

import config


def _fingerprint_offsets(file_size: int) -> list[int]:
    if file_size <= 0:
        return [0]

    last_offset = max(file_size - config.FINGERPRINT_CHUNK_SIZE, 0)
    middle_offset = max((file_size - config.FINGERPRINT_CHUNK_SIZE) // 2, 0)

    offsets = []
    for offset in (0, middle_offset, last_offset):
        if offset not in offsets:
            offsets.append(offset)
    return offsets


def build_file_fingerprint(path, *, follow_symlinks: bool = False, stat_result=None) -> Optional[str]:
    try:
        if stat_result is None:
            stat_result = os.stat(path, follow_symlinks=follow_symlinks)
        file_size = max(int(stat_result.st_size), 0)
        digest = hashlib.sha256()
        digest.update(str(file_size).encode("ascii"))
        digest.update(b"\0")
        with open(path, "rb") as handle:
            for offset in _fingerprint_offsets(file_size):
                handle.seek(offset)
                digest.update(handle.read(config.FINGERPRINT_CHUNK_SIZE))
        return f"{config.FINGERPRINT_VERSION}:{digest.hexdigest()}"
    except OSError:
        return None


# EXIF tag ids for capture timestamps.
_EXIF_SUB_IFD = 0x8769           # pointer to the Exif sub-IFD
_EXIF_DATETIME_ORIGINAL = 36867  # DateTimeOriginal — when the shutter fired
_EXIF_DATETIME = 306             # DateTime (IFD0) — fallback, usually equal for camera originals
# Formats that can actually carry capture EXIF; skip opening gif/bmp/etc.
EXIF_CAPABLE_EXTS = {".jpg", ".jpeg", ".tif", ".tiff", ".heic", ".heif", ".webp", ".png"}


def read_capture_time(path: str, filetype: str) -> Optional[datetime]:
    """Return a photo's capture time as a naive datetime, or None.

    Reads EXIF DateTimeOriginal (falling back to DateTime) for image files.
    Opening only touches the header/EXIF block, not the pixel data. Any failure
    — unreadable file, no EXIF, unsupported format, malformed timestamp — yields
    None so the caller falls back to filename ordering.

    Lives here rather than in the indexer so the remote index worker computes an
    identical value: both sides must agree, or the indexer's mtime reuse gate
    would overwrite a good capture time with None.
    """
    if filetype not in EXIF_CAPABLE_EXTS:
        return None
    try:
        with Image.open(path) as img:
            exif = img.getexif()
            if not exif:
                return None
            raw = None
            try:
                raw = exif.get_ifd(_EXIF_SUB_IFD).get(_EXIF_DATETIME_ORIGINAL)
            except Exception:
                raw = None
            if not raw:
                raw = exif.get(_EXIF_DATETIME)
            if not raw:
                return None
            # EXIF datetime format is "YYYY:MM:DD HH:MM:SS".
            return datetime.strptime(str(raw).strip(), "%Y:%m:%d %H:%M:%S")
    except Exception:
        return None


def build_media_cache_key(fingerprint: str | None, variant: str = "orig") -> Optional[str]:
    if not fingerprint:
        return None
    return f"{config.MEDIA_CACHE_KEY_PREFIX}{fingerprint}#{variant}"


def parse_media_cache_key(key: object) -> Optional[tuple[str, str]]:
    if not isinstance(key, str):
        return None

    prefix = None
    if key.startswith(config.MEDIA_CACHE_KEY_PREFIX):
        prefix = config.MEDIA_CACHE_KEY_PREFIX
    else:
        for legacy_prefix in config.LEGACY_MEDIA_CACHE_KEY_PREFIXES:
            if key.startswith(legacy_prefix):
                prefix = legacy_prefix
                break
    if prefix is None:
        return None

    payload = key[len(prefix):]
    if "#" not in payload:
        return None

    fingerprint, variant = payload.rsplit("#", 1)
    if not fingerprint or not variant:
        return None

    return fingerprint, variant


def generate_image_variants(source) -> dict[str, bytes]:
    """Generate the display + small JPEG variants for an image.

    ``source`` may be a filesystem path or a binary file-like object. Returns
    ``{'image_display': <jpeg bytes>, 'image_small': <jpeg bytes>}``.

    The logic (EXIF transpose, orientation-tag drop, exif passthrough on the
    display variant only, LANCZOS downscale, RGBA/P -> RGB, JPEG quality 85)
    matches what the app historically did inline, so variants are byte-identical
    whether produced here in the app or on the remote worker.
    """
    with Image.open(source) as orig:
        img = ImageOps.exif_transpose(orig)
        exif_bytes = None
        try:
            exif = img.getexif()
            if exif:
                exif.pop(0x0112, None)  # Drop orientation tag since we already rotated the image
                exif_bytes = exif.tobytes()
        except Exception:
            exif_bytes = None

        out: dict[str, bytes] = {}
        for variant, size in config.IMAGE_VARIANT_SIZES.items():
            thumb = img.copy()
            thumb.thumbnail(size, Image.LANCZOS)
            if thumb.mode in ("RGBA", "P"):
                thumb = thumb.convert("RGB")
            bio = io.BytesIO()
            save_kwargs = {"format": "JPEG", "quality": 85}
            if variant == "image_display" and exif_bytes:
                save_kwargs["exif"] = exif_bytes
            thumb.save(bio, **save_kwargs)
            out[variant] = bio.getvalue()
    return out

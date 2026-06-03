"""Central configuration constants shared across modules.

Pure data only — no imports and no side effects — so any module (including the
standalone remote preview worker) can ``import config`` and read just the
settings it needs, without import chains or heavy dependencies.
"""

# --- File fingerprinting (see imageproc.build_file_fingerprint) ---
FINGERPRINT_VERSION = "fp2"
FINGERPRINT_CHUNK_SIZE = 16 * 1024  # bytes sampled per chunk

# --- Media cache keys, formatted as "fp:<fingerprint>#<variant>" ---
MEDIA_CACHE_KEY_PREFIX = "fp:"
LEGACY_MEDIA_CACHE_KEY_PREFIXES = ("fid:",)

# --- Image preview variants: variant name -> max (width, height) box ---
IMAGE_VARIANT_SIZES = {
    "image_display": (1920, 1920),  # high-res "webview" variant
    "image_small": (480, 480),      # gallery thumbnail
}

# --- Preview worker API ---
# Extensions treated as images when listing files that still need previews.
IMAGE_FILETYPES = (
    ".jpg", ".jpeg", ".png", ".gif", ".bmp", ".tif", ".tiff", ".webp", ".heic", ".heif",
)
# Upper bound on a single uploaded preview variant (downscaled JPEG).
PREVIEW_UPLOAD_MAX_BYTES = 16 * 1024 * 1024

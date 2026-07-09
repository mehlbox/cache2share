"""Shared plumbing. Internal module — the entrypoint is worker.py.

Both jobs run at a storage site and are *server-driven*: they ask the app what
work is outstanding, do it against fast local disk, and push small results back
over the slow link. That shared shape — config, mount map, authenticated session,
paged fetch loop — lives here so the two workers cannot drift apart.

Depends on stdlib + requests only. The image/fingerprint/EXIF logic is imported
from the app's dependency-light ``imageproc`` module, so a fingerprint computed
here is byte-identical to one the app would compute itself.
"""
import json
import os
import sys
import time

# Make the repo root importable so `config` / `imageproc` resolve when this runs
# from a bind-mounted checkout at /app.
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import requests  # noqa: E402

import config  # noqa: E402

# Guard against silently drifting from the app's fingerprint scheme. A worker
# that computes 'fp3:' values would upload rows the app's reuse gate rejects,
# and the only symptom would be an index run that never gets faster.
_EXPECTED_FINGERPRINT_VERSION = "fp2"
if config.FINGERPRINT_VERSION != _EXPECTED_FINGERPRINT_VERSION:
    raise SystemExit(
        f"config fingerprint version is {config.FINGERPRINT_VERSION!r}, "
        f"expected {_EXPECTED_FINGERPRINT_VERSION!r}. Re-sync config.py with the app."
    )

API_KEY_HEADER = "X-Preview-Api-Key"


def log(msg, *, verbose_only=False, verbose=False):
    if verbose_only and not verbose:
        return
    print(msg, flush=True)


def load_config(path):
    if not path:
        return {}
    with open(path, "r", encoding="utf-8") as fh:
        data = json.load(fh)
    if not isinstance(data, dict):
        raise SystemExit(f"Config {path} must be a JSON object")
    return data


def build_basefolder_map(cfg):
    """Derive {basefolder -> local mount point} from the config.

    The ``shares`` list is the single source of truth shared with the mount
    script: each share that carries a ``basefolder`` is an indexed source, mapped
    to its ``local`` path. An explicit ``basefolder_map`` still wins if present
    (legacy configs), and entries merge so either form works.

    This map is also what scopes a worker to its own location: it only ever asks
    the server about, and uploads for, the basefolders it can actually see.
    """
    mapping = {}
    for share in cfg.get("shares") or []:
        basefolder = share.get("basefolder")
        local = share.get("local")
        if basefolder and local:
            mapping[basefolder] = local
    mapping.update(cfg.get("basefolder_map") or {})
    return mapping


def resolve_local_path(basefolder_map, basefolder, rel_path):
    """Map an index rel_path (e.g. 'Fotografen/2024/img.jpg') to a local file.

    Mirrors the app's `root, *parts = rel_path.split('/')`: the first segment is
    the share name, the rest is the path beneath the mapped local root.
    """
    parts = rel_path.split("/")
    if not parts:
        return None
    root = parts[0]
    rest = parts[1:]
    local_root = basefolder_map.get(root) or basefolder_map.get(basefolder)
    if not local_root:
        return None
    return os.path.join(local_root, *rest)


def resolve_server(args, cfg):
    server = (getattr(args, "server", None) or cfg.get("server_base_url") or "").rstrip("/")
    if not server:
        raise SystemExit("server_base_url is required (config or --server)")
    return server


def resolve_api_key(cfg):
    api_key = os.environ.get("PREVIEW_API_KEY") or cfg.get("api_key")
    if not api_key:
        raise SystemExit("API key required: set $PREVIEW_API_KEY or 'api_key' in config")
    return api_key


def build_session(api_key, concurrency=1):
    session = requests.Session()
    session.headers[API_KEY_HEADER] = api_key
    # Size the connection pool to the worker count so concurrent requests reuse
    # keep-alive sockets instead of warning / blocking on a full pool.
    adapter = requests.adapters.HTTPAdapter(
        pool_connections=max(1, concurrency), pool_maxsize=max(1, concurrency)
    )
    session.mount("https://", adapter)
    session.mount("http://", adapter)
    return session


def request_with_retry(session, method, url, *, timeout, retries, **kwargs):
    """Issue one request, retrying transport errors and 5xx with backoff.

    A 401/403 is fatal rather than retried — a bad key will not fix itself, and
    hammering an auth endpoint is the wrong response to being told no.
    """
    attempt = 0
    while True:
        attempt += 1
        try:
            resp = session.request(method, url, timeout=timeout, **kwargs)
        except requests.RequestException as exc:
            if attempt > retries:
                raise
            backoff = min(2 ** attempt, 30)
            log(f"  request error ({exc}); retry {attempt}/{retries} in {backoff}s")
            time.sleep(backoff)
            continue

        if resp.status_code in (401, 403):
            raise SystemExit(
                f"Authentication failed ({resp.status_code}); check PREVIEW_API_KEY."
            )
        if 500 <= resp.status_code < 600 and attempt <= retries:
            backoff = min(2 ** attempt, 30)
            log(f"  server {resp.status_code}; retry {attempt}/{retries} in {backoff}s")
            time.sleep(backoff)
            continue
        return resp


def iter_pages(session, server, path, *, basefolders, limit, timeout, retries, extra_params=None):
    """Yield pages from a keyset-paginated listing endpoint.

    `basefolders` is a list, sent as a repeated query param, so a worker fetches
    exactly the shares it can see and nothing belonging to another location.
    """
    cursor = 0
    while True:
        params = {"limit": limit, "cursor": cursor}
        if basefolders:
            params["basefolder"] = list(basefolders)
        if extra_params:
            params.update({k: v for k, v in extra_params.items() if v})

        resp = request_with_retry(
            session, "GET", f"{server}{path}",
            params=params, timeout=timeout, retries=retries,
        )
        resp.raise_for_status()
        page = resp.json()
        yield page

        next_cursor = page.get("next_cursor")
        if next_cursor is None:
            return
        cursor = next_cursor

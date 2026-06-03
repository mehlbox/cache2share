# Remote preview worker

Generates image previews **at the site where the originals live** and uploads
them to the fileshare app, so full-size originals never cross the slow link just
to make a thumbnail.

## What it does

1. `GET /api/previews/missing` — asks the app which indexed images have no cached
   preview yet (filterable by `basefolder`, `since`, `include=unmapped`).
2. For each, resolves the file on the local disk via `basefolder_map`, computes
   the `fp2:` fingerprint (reads only ~48 KB), and generates the `image_display`
   (1920px) + `image_small` (480px) JPEG variants with `imageproc`.
3. `POST /api/previews/upload` — sends the two variants + fingerprint back; the
   app stores them in its image cache and records the path→fingerprint mapping.

Idempotent: once a file's preview is cached it stops appearing in the list, so
re-runs are no-ops. Safe to run on cron.

## Install (on the remote/site host)

Copy these files to the host (keep them in one directory, or keep `config.py` /
`imageproc.py` at the repo root one level up — the script searches both):

- `preview_worker.py`
- `imageproc.py`  (from the repo root — the app's dependency-light module)
- `config.py`     (from the repo root — shared configuration constants)
- `requirements.txt`

```sh
python3 -m venv venv && . venv/bin/activate
pip install -r requirements.txt
```

`Pillow` **must** match the app's version (see `requirements.txt`) so the
generated JPEGs are byte-identical to what the app produces on-demand.

## Configure

```sh
cp preview_worker.config.example.json preview_worker.config.json
# edit basefolder_map to map each share name -> its local absolute path
export PREVIEW_API_KEY='<same value as the app's PREVIEW_API_KEY>'
```

## Run

```sh
# Dry run first: resolves paths + generates variants, uploads nothing
python3 preview_worker.py --config preview_worker.config.json --dry-run -v

# Real run, optionally limited to one share and a first bulk pass
python3 preview_worker.py --config preview_worker.config.json --basefolder "Fotografen" --unmapped-only

# Full sweep
python3 preview_worker.py --config preview_worker.config.json -v
```

The app must have `PREVIEW_API_KEY` set in its environment, otherwise the
endpoints respond `503 preview API disabled`.

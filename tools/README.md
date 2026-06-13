# Remote preview worker

## Quick start

```sh
./run_worker_docker.sh --config tools/preview_worker_config.json -v
```

Generates image previews **at the site where the originals live** and uploads
them to the fileshare app, so full-size originals never cross the slow link just
to make a thumbnail.

## What it does

1. `GET /api/previews/missing` — asks the app which indexed images have no cached
   preview yet (filterable by `basefolder`, `since`, `include=unmapped`).
2. For each, resolves the file on the local disk via the configured `shares`, computes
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

Everything lives in **one** config file — the server, the NFS host, and the list
of shares (which feeds both the temporary mounts and the worker's path
resolution). There are no site-specific names baked into any script.

```sh
cp preview_worker_config.example.json preview_worker_config.json
# edit `nfs` (host + options) and `shares` (remote export -> local mount point);
# give a share a `basefolder` only if it holds indexed images to process.
export PREVIEW_API_KEY='<same value as the app's PREVIEW_API_KEY>'
```

## Mounts (temporary)

The shares are mounted **only for the duration of a run** and unmounted again
afterwards — `run_worker_docker.sh` does this automatically (see below). To
mount/unmount by hand for debugging:

```sh
./manage_mounts.sh up    tools/preview_worker_config.json
./manage_mounts.sh down  tools/preview_worker_config.json
```

## Run

The recommended path is `run_worker_docker.sh`: it mounts the configured shares,
runs the worker in Docker, then unmounts — even on failure.

```sh
# Dry run first: resolves paths + generates variants, uploads nothing
./run_worker_docker.sh --config tools/preview_worker_config.json --dry-run -v

# Full sweep
./run_worker_docker.sh --config tools/preview_worker_config.json -v
```

Running the worker directly (deps installed on the host, shares already mounted):

```sh
python3 preview_worker.py --config preview_worker_config.json --dry-run -v
python3 preview_worker.py --config preview_worker_config.json --basefolder "Fotografen" --unmapped-only
python3 preview_worker.py --config preview_worker_config.json -v
```

The app must have `PREVIEW_API_KEY` set in its environment, otherwise the
endpoints respond `503 preview API disabled`.

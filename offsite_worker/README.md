# Offsite worker

## Entrypoint

**`worker.py` is the only entrypoint.** Everything else in this directory is an
internal module and is not runnable on its own:

```
offsite_worker/
  worker.py      ← run this
  _common.py       internal: config, mounts, HTTP session, paging
  _index.py        internal: the index job
  _previews.py     internal: the preview job
```

```sh
python3 offsite_worker/worker.py <command> --config offsite_worker/worker_config.json
# or, mounting the NFS shares for the duration of the run:
./run_worker_docker.sh <command> --config offsite_worker/worker_config.json
```

## This does not replace `update_fileindex.py`

They run on different machines and do different jobs. The worker cannot replace
the indexer; it only makes it fast.

| | runs on | owns | when |
|---|---|---|---|
| `update_fileindex.py` | app host | **the index**: walks the filesystem, creates and deletes rows, derives `basefolder` / `category` / `titel` / `performance_date` from each path, reads transcripts, recomputes hit counts | required, nightly |
| `worker.py index` | storage site | nothing — it only *fills in* `fingerprint` / `mtime` / `capture_time` on rows the indexer already created | optional, safe to schedule |
| `worker.py previews` | storage site | the image cache for one named folder | optional, manual |

The worker never walks a tree, never creates a row, never deletes one. A file it
has never heard of is simply reported back as `unknown`.

## Commands

| command | what it does |
|---|---|
| `probe` | checks this machine's `mtime` matches the app's view. **Run this first** |
| `status` | per-basefolder index coverage, as the server sees it |
| `index` | computes `fingerprint` / `mtime` / `capture_time` and uploads them. Writes DB rows only — never a byte of the image cache |
| `previews` | generates the 1920px display + 480px thumbnail variants for **one named folder** and uploads them |

There is deliberately no command that runs both.

## Why the index job exists

Those three columns are the only part of an index run that requires opening a
file. Over a slow remote mount an `open()` costs roughly 20–70× a `stat()`, so a
full pass reads every original just to derive metadata. Once the worker has
uploaded them, the indexer's `mtime` reuse gate skips the open entirely and the
run collapses to a metadata-only walk.

Everything else the indexer stores is parsed from the path and costs nothing —
which is why the worker supplies exactly these three fields and nothing more.

## Probe first

The reuse gate compares the stored `mtime` against `entry.stat().st_mtime` as
observed on the **app's** mount, using exact float equality. If this machine's
filesystem reports a different value, the gate never fires and uploading buys
nothing — with no error anywhere.

```sh
./run_worker_docker.sh probe --config offsite_worker/worker_config.json
# probe: OK — mtimes agree exactly; the indexer's reuse gate will fire.
```

After a real `index` run, confirm from the app side that the gate engaged — the
indexer logs `fingerprints: N reused (mtime unchanged), M (re)computed`. If `N`
is roughly the folder's file count, it worked.

## Previews are optional, manual, and per-folder

The app's image cache is a **bounded LRU that viewers fill on demand**, so it
holds the images people actually opened. Generating previews for a whole library
would upload tens of thousands of variants and evict exactly those.

So `previews` refuses to run without an explicit `--basefolder`, and nothing
chains it after `index`. Use it for the exceptions — a folder you know will be
opened, ahead of an event:

```sh
./run_worker_docker.sh previews --basefolder "Fotografen" \
    --config offsite_worker/worker_config.json --concurrency 4 -v
```

`--limit` caps a run, `--dry-run` generates without uploading, and
`--unmapped-only` restricts to images with no fingerprint mapping yet.

## Several storage locations

Run one worker per location, each with its own config listing only the shares it
can reach. Every request is scoped to those `basefolder`s, and uploads only ever
**UPDATE rows the app already indexed** — never insert, never delete. The
locations are therefore independent: they may run in any order, concurrently, and
none has to cover the whole index.

New files are the one thing a worker does not cover: a row must exist before it
can be enriched. `update_fileindex.py` creates it (and pays one slow read for
it), after which the worker keeps it current.

## Install (on the remote/site host)

Keep the repo checkout intact — `offsite_worker/` reads `config.py` and `imageproc.py`
from the repo root, so a fingerprint computed here is byte-identical to one the
app computes itself.

```sh
python3 -m venv venv && . venv/bin/activate
pip install -r requirements.txt
```

`Pillow` **must** match the app's version (see `requirements.txt`) so generated
JPEGs are byte-identical to what the app produces on-demand.

## Configure

Everything lives in **one** config file — the server, the NFS host, and the list
of shares (which feeds both the temporary mounts and the worker's path
resolution). No site-specific names are baked into any script.

```sh
cp worker_config.example.json worker_config.json
# edit `nfs` (host + options) and `shares` (remote export -> local mount point);
# give a share a `basefolder` only if it holds indexed files to process.
export PREVIEW_API_KEY='<same value as the app's PREVIEW_API_KEY>'
```

## Mounts (temporary)

The shares are mounted **only for the duration of a run** and unmounted again
afterwards — `run_worker_docker.sh` does this automatically. To mount/unmount by
hand for debugging:

```sh
./manage_mounts.sh up    offsite_worker/worker_config.json
./manage_mounts.sh down  offsite_worker/worker_config.json
```

## Endpoints used

| method | path | purpose |
|---|---|---|
| GET | `/api/index/status` | per-basefolder coverage |
| GET | `/api/index/stale` | rows lacking a current `fp2:` fingerprint or an `mtime` |
| POST | `/api/index/upload` | batch of `{rel_path, filename, fingerprint, mtime, capture_time}` |
| POST | `/api/index/mtime_probe` | compare worker vs. app `mtime` (max 50 paths) |
| GET | `/api/previews/missing` | indexed images without a cached preview |
| POST | `/api/previews/upload` | the two JPEG variants + fingerprint |

All are guarded by a constant-time check of `X-Preview-Api-Key`. The app must
have `PREVIEW_API_KEY` set in its environment, otherwise they respond
`503 preview API disabled`.

`capture_time` must be present on every uploaded row — send `null` when the image
carries no EXIF. The indexer reads it straight back out of any row its reuse gate
skips, so omitting it would silently persist "this image has no capture time".

## Security note

A fingerprint is a cache key, and the server cannot verify one without reading
the file — which is precisely the cost these endpoints exist to avoid. It
validates the shape (`fp2:` + 64 hex) and that the path is already indexed, but
anyone holding `PREVIEW_API_KEY` can point one indexed path at another file's
cached preview. Treat the key as a credential with real reach, and prefer a
distinct key per site if your deployment allows it.

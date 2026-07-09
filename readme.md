# Media Sharing App

Media Sharing App is a self-hosted Flask application for sharing media collections through expiring secret links. It is built around mounted folders under `/mnt` and adds search, transcription lookup, news/messages, calendar management, livestream links, and admin analytics on top of simple file access.

The project was originally tailored to church media archives, but the code is general enough for other private media libraries that need controlled folder sharing.

## What the App Does

- Publishes selected folders through expiring `secret` links.
- Generates ad hoc folder and file tokens for narrower sharing.
- Browses audio, images, video, and other files from mounted storage.
- Indexes filenames, metadata, and optional transcript files into PostgreSQL.
- Provides full-text search across filenames and transcripts.
- Shows a messages/news tab with Markdown content.
- Shows a calendar tab with Excel import/export.
- Exposes an admin area for link management, usage analytics, recent connections, and database inspection.
- Logs anonymous access activity in PostgreSQL.
- Supports QR-code generation for share links.

## Stack

- Backend: Flask and Gunicorn with threaded workers
- Frontend: server-rendered templates with JavaScript modules
- Storage: mounted media folders under `/mnt`
- Persistence: PostgreSQL for app data, diskcache SQLite files for media caches, and JSON config files
- Deployment: Docker Compose with Traefik labels
- Optional transcription: Whisper + PyTorch

## Main Files

- [flask_app/app.py](/docker/webshare/flask_app/app.py): main Flask app and routes
- [flask_app/auth.py](/docker/webshare/flask_app/auth.py): secret-link, token, and admin access control
- [flask_app/analytics.py](/docker/webshare/flask_app/analytics.py): dashboards, access logging, GeoLite lookup
- [flask_app/search.py](/docker/webshare/flask_app/search.py): search endpoint logic
- [update_fileindex.py](/docker/webshare/update_fileindex.py): filesystem and transcript indexer
- [mount_folder.sh](/docker/webshare/mount_folder.sh): optional SSH tunnel + NFS mount helper
- [offsite_worker/](/docker/webshare/offsite_worker/): index + preview jobs, run at the offsite storage location
- [transcribe_all.py](/docker/webshare/transcribe_all.py): optional bulk transcription
- [docker-compose.yml](/docker/webshare/docker-compose.yml): container runtime

## Requirements

- Docker with Compose support
- A reverse proxy or direct exposure strategy
- An external Docker network named `traefik` if you use the provided compose file unchanged
- Media folders available inside the container at `/mnt`
- Python dependencies are installed into the application image during `docker compose build`

Optional:

- `jq`, SSH, and NFS client tools for [mount_folder.sh](/docker/webshare/mount_folder.sh)
- CUDA-capable hardware for faster transcription
- A local `GeoLite2-City.mmdb` file if you do not want the app to fetch one automatically

## Quick Start

### 1. Clone the project

```bash
git clone <your-repo-url> webshare-app
cd webshare-app
```

### 2. Copy the example configuration

```bash
cp .env.example .env
cp example_config_files/app_config.json .
cp example_config_files/folder_mount_config.json .
cp example_config_files/folder_secret_config.json .
cp example_config_files/transcription_config.yml .
```

### 3. Adjust the config files

#### `.env`

Controls the container name, host rule, runtime mode, and PostgreSQL connection used by Docker Compose.

Set `DATABASE_HOST` to a stack-specific value such as `webshare-app-db` or `test-webshare-app-db`. Docker Compose builds the container `DATABASE_URL` from `POSTGRES_USER`, `POSTGRES_PASSWORD`, `POSTGRES_DB`, and `DATABASE_HOST`; the `DATABASE_URL` entry in `.env` is only for scripts run outside Docker Compose.

#### `app_config.json`

Set at least these values:

- `SECRET_KEY`: Flask session signing key
- `ADMIN_KEY`: admin login key
- `SALT`: token signing salt
- `TITLE_SHORT` and `TITLE_LONG`: branding
- `BASE_DIR`: usually `/mnt`
- `LIVESTREAM_URL` and `LIVESTREAM_STATUS_URL`: optional livestream integration
- `filecache_size_limit_*`: cache size limits per media type
- `access_burst_dedup_seconds`: seconds during which repeated accesses to the same file by the same visitor count as one analytics access; set to `0` to disable

#### `folder_secret_config.json`

Defines the main share links. Each entry contains:

- `secret`: the link secret
- `validity`: expiration date in `DD.MM.YYYY`
- `folders`: one or more shared folders with `foldername` and `folderpath`

The `folderpath` values must exist on disk and typically point to mounted folders below `/mnt`.

#### `folder_mount_config.json`

Optional. Used by [mount_folder.sh](/docker/webshare/mount_folder.sh) if your media is reached through SSH-forwarded NFS mounts.

#### `transcription_config.yml`

Optional. Used by [transcribe_all.py](/docker/webshare/transcribe_all.py) to define which folders to scan and which Whisper model to load.

### 4. Make sure `/mnt` contains the configured folders

You can:

- bind mount folders from the host directly
- mount network storage on the host before starting Docker
- use [mount_folder.sh](/docker/webshare/mount_folder.sh) to maintain SSH-forwarded NFS mounts

### 5. Start the application

```bash
docker compose up -d --build
```

The built image contains the packages from `requirements.txt`. The container then runs:

- `flask run` in development
- threaded Gunicorn workers in production, sized through the `GUNICORN_*` environment variables

### 6. Open the app

User access is normally granted through a URL containing a `secret` query parameter.

Example:

```text
https://your-domain.example/?secret=YOUR_SECRET
```

Admin access starts at:

```text
https://your-domain.example/admin
```

## Data and Generated Files

These files are created or updated by the app:

- `messages.json`: stored news/messages
- `calendar.db`: calendar entries
- PostgreSQL `files`: indexed filesystem and transcript data
- PostgreSQL `file_access_log`: anonymous access log and analytics source
- `filecache_*` directories: on-disk caches for different file types

Each `filecache_*` directory is a diskcache store using a `least-recently-used`
eviction policy, bounded by the matching `filecache_size_limit_*` value in
`app_config.json`. Entries that diskcache tracks are evicted automatically once a
cache grows past its limit, so routine cache maintenance needs no command.

Payload files that diskcache has stopped tracking are not covered by that
eviction and are not cleaned up by any script shipped with the project. If a
`filecache_*` directory is much larger on disk than the entry count on the admin
cache-statistics page suggests, that gap is untracked files and has to be
reclaimed manually.

## Search and Transcript Workflow

The search UI depends on the PostgreSQL `files` table, which is built from the folders listed in `folder_secret_config.json`.

Rebuild the index with:

```bash
docker compose exec flask-app python update_fileindex.py
```

If transcript markdown files exist in a sibling `Transkription/` folder, the indexer includes them in full-text search.

Besides filenames and transcripts, the indexer records each image's EXIF capture
time (used to order galleries chronologically) and a content fingerprint (used as
the media cache key). Files whose `mtime` has not changed since the last run keep
their stored fingerprint and are not re-read.

### `update_fileindex.py` vs. the offsite worker

They are not alternatives. `update_fileindex.py` runs on the app host and **owns
the index**: it walks the filesystem, creates and deletes rows, derives the
path-based columns, and reads transcripts. It is required, and it is what the
nightly cron runs.

[offsite_worker/](/docker/webshare/offsite_worker/) runs at a storage site and owns nothing. Its
`index` job only fills in the three columns that require opening a file —
`fingerprint`, `mtime`, `capture_time` — on rows the indexer already created.
Doing that where the bytes are local is what lets `update_fileindex.py` skip
reading originals across the mount, turning a pass that opens every file into a
metadata-only walk. It is an optional accelerator; without it the indexer simply
reads the files itself, more slowly.

## Image Preview Workflow

Thumbnails are served **only** from the image cache. A request for a thumbnail
that is not cached returns `204 No Content` and the client shows a placeholder;
the app never resizes an original on demand to answer a thumbnail request. This
keeps a freshly opened folder from stalling on the media storage.

The cache is filled **on demand, by viewers**. Opening an image in the full view
generates both the 1920px display and the 480px thumbnail variant and caches
them, so a thumbnail appears once anyone has viewed the image. Because the cache
is a bounded LRU, this is what keeps it holding the images people actually look
at.

Pre-generating previews is therefore the exception, not the routine. When you do
need a folder warm ahead of time, run the preview job of the offsite worker **at
the site where the originals live**, naming the folder explicitly:

```bash
./run_worker_docker.sh previews --basefolder "Fotografen" \
    --config offsite_worker/worker_config.json -v
```

It refuses to run without `--basefolder`: sweeping a whole library would upload
tens of thousands of variants and evict the viewer-warmed ones. Generating
previews on the app host instead would read every full-size original back across
the mount, which is precisely what the worker exists to avoid. See
[offsite_worker/README.md](/docker/webshare/offsite_worker/README.md).

## Optional Transcription Workflow

Install the heavier transcription dependencies when needed:

```bash
pip install -r requirements_transcription.txt
```

Then run:

```bash
python3 transcribe_all.py
```

The script scans configured folders for `.mp3` files, creates `Transkription/*.md` files, and applies replacements from [error_correction.json](/docker/webshare/error_correction.json).

## Optional Mount Helper

[mount_folder.sh](/docker/webshare/mount_folder.sh) can establish SSH tunnels and mount remote NFS shares locally. It expects:

- `jq`
- SSH access to the remote host
- NFS client utilities such as `mount.nfs` or `mount.nfs4`
- permission to run `sudo mount`

Run it with:

```bash
./mount_folder.sh folder_mount_config.json
```

For automatic recovery after a dead SSH tunnel, run the helper at least once per
minute from cron:

```cron
* * * * * /path/to/app/mount_folder.sh /path/to/app/folder_mount_config.json
```

## Admin Features

After admin login, the app exposes tools for:

- managing secret-folder definitions
- creating and editing messages
- creating and editing calendar entries
- generating QR codes for share links
- viewing recent connections
- inspecting download analytics and maps
- reviewing indexed search data

## Deployment Notes

- The provided [docker-compose.yml](/docker/webshare/docker-compose.yml) assumes Traefik and an external Docker network named `traefik`.
- The compose file bind-mounts `/mnt` from the host into the container.
- In production mode, the app runs behind threaded Gunicorn workers on port `5000`.
- Geo-location lookup uses `GeoLite2-City.mmdb`. If the file is missing, the app attempts to download it automatically.

## Upgrading an Existing Installation

Schema changes apply themselves. On every start, `db.py` runs idempotent
`ALTER TABLE ... ADD COLUMN IF NOT EXISTS` and `CREATE INDEX IF NOT EXISTS`
statements, so an updated instance brings its own `files` table up to date with
no manual migration step and no separate migration script.

New columns arrive empty, though, and nothing backfills them automatically. After
updating to a version that adds indexed columns, rebuild the index once:

```bash
docker compose up -d --build
docker compose exec flask-app python update_fileindex.py
```

Until that run finishes, the app stays healthy but degrades in two visible ways:
galleries fall back to filename order instead of EXIF capture time, and
thumbnails whose fingerprint is not yet known are served as placeholders. The
offsite worker's `index` job resolves both without waiting for the slow pass,
because it uploads the same fingerprints from the storage site.

Expect the first index run after such an upgrade to take noticeably longer than a
normal one. Every file is opened once to compute its fingerprint, since none of
the stored rows carry one yet. Subsequent runs skip files whose `mtime` is
unchanged and are fast again.

Note that the whole schema step runs inside a single transaction. The
`ALTER TABLE` statements take an `ACCESS EXCLUSIVE` lock on the `files` table and
hold it until the new indexes have finished building, so on a large table the
first start after an upgrade can block queries against `files` for that period.

## Development Notes

- Flask code, frontend assets, HTML templates, and custom logo files live in [flask_app](/docker/webshare/flask_app).
- Standalone maintenance scripts remain at the repository root.
- The current repository contains runtime data files alongside source files. For a clean deployment, treat databases, caches, and generated files as environment state.

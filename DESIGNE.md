# Design & Architektur

Dieses Dokument beschreibt das technische Design, die Architektur und die UI/UX-Konventionen der Anwendung.

---

## Inhaltsverzeichnis

1. [Überblick](#überblick)
2. [Systemarchitektur](#systemarchitektur)
3. [Backend-Module](#backend-module)
4. [Datenbank-Schema](#datenbank-schema)
5. [Caching-Strategie](#caching-strategie)
6. [Sicherheitskonzept](#sicherheitskonzept)
7. [Frontend-Architektur](#frontend-architektur)
8. [Design-System (UI)](#design-system-ui)
9. [Deployment](#deployment)
10. [Verbesserungsvorschläge](#verbesserungsvorschläge)

---

## Überblick

Die Anwendung ist ein selbst-gehostetes Flask-Medienportal für Kirchengemeinden. Besucher gelangen über zeitlich begrenzte **Secret-Links** in freigegebene Ordner und können Audio-, Video- und Bilddateien direkt im Browser abspielen oder herunterladen. Admins verwalten Freigaben, sehen Nutzungsstatistiken und können die Suchindizes pflegen.

**Kernanforderungen:**
- Kontrollierter Zugang über ablaufende Freigabe-Links (keine Benutzerkonten)
- Effizientes Ausliefern großer Mediendateien (Range-Requests, Disk-Cache)
- Volltext-Suche in Dateinamen und Whisper-Transkripten
- Admin-Analytics ohne externe Dienste (PostgreSQL-lokal)

---

## Systemarchitektur

```
Internet
   │
   ▼
Traefik (Reverse Proxy, TLS-Terminierung, HTTP→HTTPS-Redirect)
   │
   ▼
Docker Container (python:3.11-slim)
   ├── Gunicorn (4 Worker, kein eventlet)
   │      └── Flask App (flask_app/app.py)
   │             ├── flask_app/auth.py                   – Zugangskontrolle
   │             ├── flask_app/analytics.py              – Statistiken / Logging
   │             ├── flask_app/search.py                 – Suchendpunkt
   │             ├── helperfunctions.py                  – geteilt mit Offline-Skripten
   │             ├── cache_analyzer.py                   – Cache-Statistiken (Bibliothek, read-only)
   │             ├── flask_app/fileindex_analyzer.py     – Ordner-Statistiken
   │             ├── flask_app/fileindex_browser.py      – Rohdaten-Browser (files)
   │             ├── flask_app/fileaccesslog_browser.py  – Rohdaten-Browser (Zugriffslog)
   │             └── flask_app/folder_secret_config_editor.py
   │
   ├── PostgreSQL 16 (separater Container, ./pgdata als Host-Volume)
   │      ├── files                   – Dateiindex, Transkripte, EXIF-Zeit, Fingerprint
   │      ├── file_path_fingerprints  – Pfad→Fingerprint-Zuordnung (Cache-Keys)
   │      ├── file_access_log         – Zugriffslog (anonym)
   │      └── search_log              – Suchanfragen-Log
   │
   ├── diskcache (5 separate Caches, je nach Medientyp)
   │      filecache_audio/, filecache_image/, filecache_image_full/,
   │      filecache_video/, filecache_other/
   │
   └── Mounted Storage /mnt   – Originaldateien (rshared bind-mount)
```

**Kommunikation zwischen Client und Server:**
- Normale Seitenaufrufe: serverseitig gerendertes HTML (Jinja2)
- Ordner-Navigation, Suche: JSON-API via `fetch()` (AJAX)
- Verbindungsmonitor: REST-Polling alle 10 s gegen `/api/recent_connections`
- Datei-Streaming: HTTP Range-Requests mit `send_file()`

---

## Backend-Module

| Datei | Zweck |
|---|---|
| `flask_app/app.py` | Flask-App, alle Routen, Middleware, Cache-Initialisierung, CSRF/Rate-Limiting |
| `flask_app/auth.py` | Secret-Link-Validierung, Token-Erzeugung/-Prüfung, Admin-Session, `require_admin`/`require_secret` Dekoratoren. Secrets (`SECRET_KEY`, `ADMIN_KEY`, `SALT`) werden ausschließlich aus Umgebungsvariablen gelesen. |
| `flask_app/analytics.py` | Zugriffslogging (PostgreSQL), GeoIP-Auflösung, Dashboard-Datenquellen |
| `flask_app/search.py` | Suchendpunkt mit SQLAlchemy-Query-Builder, Input-Validierung, Ordner-Filterung. Nutzt `ILIKE` für case-insensitive Suche. |
| `db.py` | SQLAlchemy Engine + scoped Session. Richtet beim Start automatisch pg_trgm-GIN-Indexes ein und wendet idempotente Schema-Migrationen an (`ADD COLUMN IF NOT EXISTS`), sodass aktualisierte Instanzen ohne Migrationsskript starten. |
| `models.py` | SQLAlchemy ORM-Modelle (`FileIndexEntry`, `FilePathFingerprint`, `FileAccessLog`, `SearchLog`) |
| `helperfunctions.py` | Datumserkennung aus Dateinamen, Kategorie-Erkennung per Keyword-Matching, Toplist-Cache |
| `imageproc.py` | Datei-Fingerprints (`fp2:`-Stichproben-Hash) und Cache-Key-Aufbau, Bildvarianten-Erzeugung |
| `update_fileindex.py` | Filesystem-Walker; befüllt die PostgreSQL-`files`-Tabelle inkl. EXIF-Aufnahmezeit und Fingerprint (Offline-Skript) |
| `offsite_worker/worker.py` | Offsite-Worker am Speicherort (langsam angebundener Storage): liefert Fingerprint/mtime/EXIF-Zeit sowie Vorschaubilder per API (`index`, `previews`) |
| `cache_analyzer.py` | Liest diskcache-Metadaten für die Admin-Statistikseite (read-only, keine CLI) |
| `fileindex_analyzer.py` | Admin-Analyse: Ordner-Übersichten, Kategorien, Dateitypen |
| `fileindex_browser.py` | Admin-Rohdaten-Browser für die `files`-Tabelle (paginiert, filterbar) |
| `fileaccesslog_browser.py` | Admin-Rohdaten-Browser für `file_access_log` (paginiert, filterbar) |
| `folder_secret_config_editor.py` | CRUD-Operationen auf `folder_secret_config.json` über die Admin-UI |
| `transcribe_all.py` / `transcribe_single_file.py` | Offline-Whisper-Transkription |

### Route-Übersicht (`flask_app/app.py`)

| Route | Methode | Auth | Beschreibung |
|---|---|---|---|
| `/` und `/<path>` | GET | Secret | Catch-All: Haupt-SPA (Tab-Layout) |
| `/api/path/` und `/api/path/<path>` | GET | Secret | Ordnerinhalt als JSON |
| `/media/<path>` | GET/HEAD | Secret+Token | Datei-Streaming (Range-fähig) |
| `/admin` | GET | – | Admin-Login-Seite |
| `/admin/login` | POST | – | Admin-Anmeldung |
| `/admin/logout` | POST | Admin | Admin-Abmeldung |
| `/searchcommand` | POST | Secret | Suchendpunkt |
| `/mylinks` | GET | Secret | Eigene Freigabe-Links |
| `/dashboard` | GET | Admin | Nutzungsstatistiken |
| `/file_access` | GET | Admin | Dateizugriffsliste |
| `/connections` | GET | Admin | Verbindungsmonitor |
| `/songs_dashboard` | GET | Admin | Toplist-Auswertung |
| `/admin/folder_secret_config_editor` | GET/POST | Admin | Freigabe-Verwaltung |
| `/admin/cache_stats` | GET | Admin | Cache-Statistiken |
| `/admin/fileindex_analyzer` | GET | Admin | Ordner-Auswertung |
| `/admin/fileindex_browser` | GET | Admin | Dateiindex-Rohdaten |
| `/admin/fileaccesslog_browser` | GET | Admin | Zugriffslog-Rohdaten |
| `/admin/generate_qr/<secret>` | GET | Admin | QR-Code-Generator |
| `/api/recent_connections` | GET | Admin | Letzte Verbindungen (REST) |

---

## Datenbank-Schema

### PostgreSQL — `files`

```sql
CREATE TABLE files (
    id               SERIAL PRIMARY KEY,
    relative_path    TEXT,          -- Pfad relativ zu basefolder
    basefolder       TEXT,          -- Name des Freigabe-Ordners
    filename         TEXT,
    filetype         TEXT,          -- .mp3, .mp4, .jpg, .sng, …
    category         TEXT,          -- Predigt|Chor|Lied|… (keyword-extrahiert)
    titel            TEXT,
    name             TEXT,
    performance_date DATE,          -- aus Dateiname extrahiert
    site             TEXT,
    transcript       TEXT,          -- Whisper-Volltext (Markdown)
    hitcount         INTEGER DEFAULT 0,
    UNIQUE(relative_path, filename)
);

-- GIN-Trigram-Indexes für schnelle ILIKE-Suchen (automatisch via db.py):
CREATE INDEX idx_files_filename_trgm   ON files USING GIN (filename    gin_trgm_ops);
CREATE INDEX idx_files_relpath_trgm    ON files USING GIN (relative_path gin_trgm_ops);
CREATE INDEX idx_files_transcript_trgm ON files USING GIN (transcript   gin_trgm_ops);
CREATE INDEX idx_files_basefolder      ON files (basefolder);
CREATE INDEX idx_files_performance_date ON files (performance_date);
CREATE INDEX idx_files_filetype        ON files (filetype);
```

### PostgreSQL — `file_access_log`

Speichert anonymisierte Zugriffe: Zeitstempel (timestamptz), Dateipfad, Größe, MIME-Typ, Stadt, Land, User-Agent, Gerät-ID, Cache-Status, Koordinaten.

### Konfigurationsdateien (JSON)

| Datei | Inhalt |
|---|---|
| `app_config.json` | App-Titel, SECRET_KEY, ADMIN_KEY, SALT, Cache-Limits, Kategorie-Keywords, Livestream-URL |
| `folder_secret_config.json` | Freigabe-Einträge: `secret`, `validity` (DD.MM.YYYY), `folders` (foldername + folderpath) |
| `folder_mount_config.json` | SSH/NFS-Mount-Konfiguration für `mount_folder.sh` |

---

## Caching-Strategie

Mediendateien werden beim ersten Zugriff vom Originalspeicher (`/mnt`) in den passenden diskcache kopiert. Bei Folge-Zugriffen wird die gecachte Version ausgeliefert und der LRU-Zeitstempel explizit aktualisiert (`cache.touch()`).

| Cache | Pfad | Standard-Limit | Eviction |
|---|---|---|---|
| Audio | `filecache_audio/` | 64 GB | LRU |
| Image (Thumbnail) | `filecache_image/` | 32 GB | LRU |
| Image (Vollbild) | `filecache_image_full/` | 32 GB | LRU |
| Video | `filecache_video/` | 32 GB | LRU |
| Sonstige | `filecache_other/` | 16 GB | LRU |

**Besonderheit:** Bilder werden in drei Varianten gecacht:
- **Thumbnail** (480×480 px, JPEG 85 %, `cache_image`) – für die Galerie-Vorschau
- **Anzeigebild** (max. 1920×1920 px, JPEG 85 %, `cache_image`) – für die Vollbild-Ansicht im Browser
- **Original** (unveränderte Originaldatei, `cache_image_full`) – ausschließlich für den Download

Beim ersten Anzeige-Zugriff werden Thumbnail und Anzeigebild in einem Schritt erzeugt und beide in `cache_image` gespeichert. Das Original wird dabei opportunistisch in `cache_image_full` vorgehalten, damit ein späterer Download keine erneute Leseoperation von `/mnt` auslöst.

---

## Sicherheitskonzept

### Zugriffskontrolle

- **Secret-Links**: HMAC-signierte Secrets mit Ablaufdatum in `folder_secret_config.json`. Secrets werden im Session-Cookie gespeichert.
- **Admin-Session**: Admin-Key wird nie im URL übermittelt (POST-only Login). Der Session-Fingerprint (`_admin_fp`) bindet die Session an den aktuellen ADMIN_KEY – nach Key-Rotation werden alle alten Sessions sofort invalidiert.
- **Datei-Tokens**: Kurzlebige HMAC-Tokens für einzelne Dateien/Ordner (`SALT` + zlib-komprimierte Payload).

### Middleware (`flask_app/app.py` `security_guard`)

1. **CSRF-Token** für alle mutierende Requests (POST/PUT/PATCH/DELETE): Token im Session und in jedem Formular/Request-Header (`X-CSRF-Token`). Vergleich mit `secrets.compare_digest()`.
2. **Rate-Limiting**: In-Memory Token-Bucket pro IP + Endpunkt. Separate Regeln für kritische Endpoints (z. B. `searchcommand`: 20/min). Mutating-Requests ohne explizite Regel: 60/min.
3. **ProxyFix**: `x_for=1, x_proto=1` für korrekte IP-Erkennung hinter Traefik.
4. **Session-Cookie**: `SameSite=None; Secure` in Production.

### Input-Validierung (`flask_app/search.py`)

- Query-Länge begrenzt (200 Zeichen), max. 8 Suchwörter
- Datum-Format strikt validiert (`YYYY-MM-DD`)
- LIKE-Wildcards werden escaped (`_escape_like()`)
- Erlaubte Ordner werden aus der Session gefiltert (kein Path-Traversal)

---

## Frontend-Architektur

### Template-Hierarchie

```
base.html
├── app.html          – Haupt-UI (Tabs, Galerie, Suche)
├── mylinks.html      – Eigene Links mit QR-Code
├── admin_login.html  – Login-Formular
├── dashboard.html    – Statistik-Charts
├── connections.html  – Echtzeit-Verbindungsliste
├── file_access.html  – Dateizugriffsliste
├── songs_dashboard.html – Toplist
├── folder_secret_config_editor.html
├── fileindex_analyzer.html
├── cache_stats.html
└── view_token.html
```

`base.html` enthält:
- Sticky Header mit Logo und Titel
- Optionale Admin-Navigationsleiste (scrollbar, mit Dropdown)
- Abgelaufene-Freigaben-Warnung (Admin)
- `#page-content` Container (wird vom Page Router ausgetauscht)
- Globaler Audio-Player (Footer, immer sichtbar)

### JavaScript-Module (`flask_app/static/`)

| Datei | Verantwortlichkeit |
|---|---|
| `page_router.js` | SPA-ähnliche Navigation: `fetch()` → DOM-Swap von `#page-content`, History API, Head-Tags nachladen |
| `page_registry.js` | Lebenszyklusmanagement: `initPage()` / `destroyCurrent()` je nach `data-page-id` |
| `app.js` | Ordner-Navigation, Dateilisten, Galerie-Rendering, Transkript-Modal |
| `audioplayer.js` | Globaler Audio-Player: Play/Pause, Timeline, Download, Minimize |
| `gallery.js` | Bild-Galerie mit Lightbox |
| `search.js` | Suchformular, Ergebnisse, Transcript-Highlight |
| `general.js` | Admin-Dropdown-Repositionierung, Card-Collapse |
| `functions.js` | `escapeHtml()`, `sanitizeHtml()` – werden früh geladen |
| `dashboard.js` | Admin-Statistik-Charts (nur für Admins geladen) |
| `connections.js` | Verbindungsmonitor mit Karte, REST-Polling (nur für Admins) |
| `file_access.js` | Dateizugriffsliste (nur für Admins) |
| `folder_secret_config_editor.js` | Freigabe-Editor (nur für Admins) |
| `fileindex_analyzer.js` | Ordner-Auswertung (nur für Admins) |
| `fileindex_browser.js` | Dateiindex-Rohdaten-Browser (nur für Admins) |
| `fileaccesslog_browser.js` | Zugriffslog-Rohdaten-Browser (nur für Admins) |
| `sw.js` | Service Worker (PWA-Manifest vorhanden, kein Offline-Caching) |

**Navigationsmodell:** Links mit `data-ajax-nav` werden vom Page Router abgefangen. Bei Fehler fällt er auf `window.location.href` zurück. Seiten-spezifische Ressourcen werden über `data-page-head`-Attribute im `<head>` nachgeladen und beim Verlassen der Seite wieder entfernt.

**JS-Trennung nach Rolle:** Admin-spezifische Module werden in `base.html` nur gerendert wenn `admin_enabled` gesetzt ist.

---

## Design-System (UI)

### Farbpalette (`theme.css`)

| Variable | Wert | Verwendung |
|---|---|---|
| `--brand-ink` | `#0f172a` | Primärtext, dunkle Akzente |
| `--brand-navy` | `#14213d` | Header-Hintergrund, Sekundär |
| `--brand-sky` | `#3b82f6` | Hover-Akzente, Links, Buttons |
| `--brand-aqua` | `#22d3ee` | Gradient-Highlight (Hintergrund) |
| `--brand-sand` | `#f5f3ef` | Unbenutzt / Reserve |
| `--light-background` | `#f5f7fb` | Seiten-Hintergrund |
| `--dark-background` | `#0f172a` | Header, dunkle Elemente |
| `--main-text-color` | `#1f2937` | Fließtext |
| `--header-text-color` | `#e5e7eb` | Text im Header |
| `--selected-background` | `#e2ecff` | Selektierter Zustand |
| `--border-color` | `#d9e2ec` | Karten-Rahmen, Trennlinien |
| `--muted-text` | `#6b7280` | Sekundärer Text |
| `--card-shadow` | `0 12px 30px rgba(12,74,110,0.12)` | Karten-Schatten |

### Typografie

- **Schriftart**: Manrope (Google Fonts), Fallback: Segoe UI, sans-serif
- **Gewichte**: 400 (normal), 500, 600, 700, 800 (Headlines)
- **Line-Height**: 1.6 · **Letter-Spacing**: 0.01em

### Hintergrund-Effekt

Der Seiten-Hintergrund kombiniert zwei radiale Gradienten (Aqua links-oben, Sky rechts-oben) über `--light-background`. Das ergibt einen subtilen Farbverlauf ohne harte Kanten.

### Karten-Komponente

Datei- und Ordner-Einträge nutzen ein einheitliches Karten-Muster:
- Weiße Hintergrundfläche, `border-radius: 12px`
- `box-shadow: var(--card-shadow)`
- Hover: blauer Rahmen (`var(--brand-sky)`), stärkerer Schatten, `translateY(-1px)`
- Grid-Layout: 1fr auto (Text + Aktions-Buttons)

### Audio-Player

Glassmorphismus-Stil: `backdrop-filter: blur(10px) saturate(135%)`, semitransparenter Hintergrund, doppelter Border (CSS `border` + `outline`). Fest im Footer verankert (`position: sticky`), minimierbar.

### Wasserzeichen

In `<main>` wird das Logo als `::before`-Pseudo-Element mit `opacity: 0.03` und `filter: blur(3px)` im Hintergrund platziert – rein dekorativ, kein Einfluss auf Interaktion.

### Responsive

- `max-width: 1200px` Container, 95% Breite
- Admin-Nav: horizontal scrollbar auf kleinen Bildschirmen
- Grid-Layouts: `repeat(auto-fit, minmax(...))` für Ordner-Kacheln
- Kein eigenes Dark-Mode-Konzept (auskommentierte Alternative in `theme.css` vorhanden)

---

## Deployment

```
Docker Compose (docker-compose.yml)
├── flask-app: python:3.11-slim
│    ├── Volumes: ./ → /app, /mnt → /mnt (rshared)
│    ├── Production:  gunicorn -w 4 -b 0.0.0.0:5000 flask_app.app:app
│    └── Development: flask run --host=0.0.0.0 --reload
├── db: postgres:16-alpine
│    └── Volume: ./pgdata → /var/lib/postgresql/data (Host-Verzeichnis)
└── Labels: Traefik HTTP→HTTPS + TLS (Let's Encrypt)

Netzwerk: externes Docker-Netzwerk "traefik"
Umgebungsvariablen: via .env-Datei (Vorlage: .env.example)
```

**Abhängigkeiten** werden beim Container-Start via `pip install -r requirements.txt` installiert (kein separater Build-Step). Kein `eventlet`.

---

## Verbesserungsvorschläge

Die folgenden Punkte sind bekannte Einschränkungen oder offene Entscheidungen.

### 1. Rate-Limiting nicht worker-übergreifend

**Status:** Bekannte Einschränkung, akzeptiert.

`_rate_limit_buckets` ist eine In-Memory-Struktur. Mit 4 Gunicorn-Workern zählt jeder Worker separat – bei gleichmäßiger Last entspricht der effektive Grenzwert dem 4-fachen des konfigurierten Wertes.

**Empfehlung:** Für striktes Rate-Limiting Redis als Backend verwenden (z. B. `flask-limiter` mit Redis-Storage).

### 2. Kein eigener Build-Step im Container

**Status:** Akzeptiert (wenige Abhängigkeiten, kurze Installationszeit).

`pip install -r requirements.txt` läuft bei jedem Container-Start. Bei einer deutlichen Zunahme der Abhängigkeiten wäre ein eigenes `Dockerfile` mit vorkompiliertem Image sinnvoll.

### 3. Dark Mode / PWA

**Status:** Bewusste Entscheidung – bleibt vorerst so.

`theme.css` enthält eine auskommentierte alternative Farbpalette. `sw.js` ist vorhanden, aber ohne Offline-Caching.

**Problem:** `pip install -r requirements.txt` läuft bei jedem Container-Start neu. Das verlängert den Start erheblich und erfordert Internet-Zugang beim Starten.

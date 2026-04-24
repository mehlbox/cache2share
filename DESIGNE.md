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
- Admin-Analytics ohne externe Dienste (alles SQLite-lokal)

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
   ├── Gunicorn (1 Worker, eventlet)
   │      └── Flask App (app.py)
   │             ├── auth.py         – Zugangskontrolle
   │             ├── analytics.py    – Statistiken / Logging
   │             ├── search.py       – Suchendpunkt
   │             ├── helperfunctions.py
   │             ├── cache_analyzer.py
   │             ├── search_db_analyzer.py
   │             └── folder_secret_config_editor.py
   │
   ├── SQLite-Datenbanken (im Container-Verzeichnis /app)
   │      ├── search.db        – Dateiindex + Transkripte
   │      ├── access_log.db    – Zugriffslog (anonym)
   │      └── calendar.db      – Kalendereinträge
   │
   ├── diskcache (5 separate Caches, je nach Medientyp)
   │      filecache_audio/, filecache_image/, filecache_image_full/,
   │      filecache_video/, filecache_other/
   │
   └── Mounted Storage /mnt   – Originaldateien (rshared bind-mount)
```

**Kommunikation zwischen Client und Server:**
- Normale Seitenaufrufe: serverseitig gerendertes HTML (Jinja2)
- Ordner-Navigation, Suche, Nachrichten, Kalender: JSON-API via `fetch()` (AJAX)
- Echtzeit-Verbindungsmonitor: Flask-SocketIO (Eventlet, polling/WS)
- Datei-Streaming: HTTP Range-Requests mit `send_file()`

---

## Backend-Module

| Datei | Zweck |
|---|---|
| `app.py` | Flask-App, alle Routen, Middleware, Cache-Initialisierung, CSRF/Rate-Limiting |
| `auth.py` | Secret-Link-Validierung, Token-Erzeugung/-Prüfung, Admin-Session, `require_admin`/`require_secret` Dekoratoren |
| `analytics.py` | Zugriffslogging (`access_log.db`), GeoIP-Auflösung, Dashboard-Datenquellen, SocketIO-Events |
| `search.py` | Suchendpunkt mit SQL-Builder, Input-Validierung, Ordner-Filterung |
| `helperfunctions.py` | Datumserkennung aus Dateinamen, Kategorie-Erkennung per Keyword-Matching, Toplist-Cache |
| `index_for_search.py` | Filesystem-Walker; befüllt `search.db` (Offline-Skript) |
| `cache_analyzer.py` | Liest diskcache-Metadaten für die Admin-Statistikseite |
| `search_db_analyzer.py` | Admin-Analyse des Suchindex (Ordner-Übersichten, rohe SQL-Abfragen) |
| `folder_secret_config_editor.py` | CRUD-Operationen auf `folder_secret_config.json` über die Admin-UI |
| `apply_correction.py` | Nachträgliche Korrekturen an Transkripten |
| `audioSegmenter.py` | Teilt Audiodateien für die Transkription |
| `transcribe_all.py` / `transcribe_single_file.py` | Offline-Whisper-Transkription |
| `purge_cache_folder.py` | Offline-Werkzeug zum Leeren einzelner Caches |

### Route-Übersicht (app.py)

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
| `/connections` | GET | Admin | Echtzeit-Verbindungen |
| `/songs_dashboard` | GET | Admin | Toplist-Auswertung |
| `/admin/folder_secret_config_editor` | GET/POST | Admin | Freigabe-Verwaltung |
| `/admin/cache_stats` | GET | Admin | Cache-Statistiken |
| `/admin/search_db_analyzer` | GET | Admin | Suchindex-Analyse |
| `/admin/generate_qr/<secret>` | GET | Admin | QR-Code-Generator |
| `/api/recent_connections` | GET | Admin | Echtzeit-Verbindungen (REST-Fallback) |

---

## Datenbank-Schema

### search.db — `files`

```sql
CREATE TABLE files (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    relative_path    TEXT,          -- Pfad relativ zu basefolder
    basefolder       TEXT,          -- Name des Freigabe-Ordners
    filename         TEXT,
    filetype         TEXT,          -- audio|video|image|liedtext|other
    category         TEXT,          -- Predigt|Chor|Lied|… (keyword-extrahiert)
    titel            TEXT,
    name             TEXT,
    performance_date TEXT,          -- ISO-Datum (aus Dateiname extrahiert)
    site             TEXT,
    transcript       TEXT,          -- Whisper-Volltext (Markdown)
    hitcount         INTEGER DEFAULT 0,
    UNIQUE(relative_path, filename)
);
```

### access_log.db — `file_access_log`

Speichert anonymisierte Zugriffe: Zeitstempel, Dateipfad, Größe, MIME-Typ, Stadt, Land, User-Agent, Cache-Status.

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

### Middleware (app.py `security_guard`)

1. **CSRF-Token** für alle mutierende Requests (POST/PUT/PATCH/DELETE): Token im Session und in jedem Formular/Request-Header (`X-CSRF-Token`). Vergleich mit `secrets.compare_digest()`.
2. **Rate-Limiting**: In-Memory Token-Bucket pro IP + Endpunkt. Separate Regeln für kritische Endpoints (z. B. `searchcommand`: 20/min). Mutating-Requests ohne explizite Regel: 60/min.
3. **ProxyFix**: `x_for=1, x_proto=1` für korrekte IP-Erkennung hinter Traefik.
4. **Session-Cookie**: `SameSite=None; Secure` in Production.

### Input-Validierung (search.py)

- Query-Länge begrenzt (200 Zeichen), max. 8 Suchwörter
- Datum-Format strikt validiert (`YYYY-MM-DD`)
- LIKE-Wildcards werden escaped (`_escape_like()`)
- Erlaubte Ordner werden aus der Session gefiltert (kein Path-Traversal)

---

## Frontend-Architektur

### Template-Hierarchie

```
base.html
├── app.html          – Haupt-UI (Tabs, Galerie, Suche, Nachrichten, Kalender)
├── mylinks.html      – Eigene Links mit QR-Code
├── admin_login.html  – Login-Formular
├── dashboard.html    – Statistik-Charts
├── connections.html  – Echtzeit-Verbindungsliste
├── file_access.html  – Dateizugriffsliste
├── songs_dashboard.html – Toplist
├── folder_secret_config_editor.html
├── search_db_analyzer.html
├── cache_stats.html
├── view_token.html
└── Partials: messages_section.html, calendar_section.html
```

`base.html` enthält:
- Sticky Header mit Logo und Titel
- Optionale Admin-Navigationsleiste (scrollbar, mit Dropdown)
- Abgelaufene-Freigaben-Warnung (Admin)
- `#page-content` Container (wird vom Page Router ausgetauscht)
- Globaler Audio-Player (Footer, immer sichtbar)

### JavaScript-Module (static/)

| Datei | Verantwortlichkeit |
|---|---|
| `page_router.js` | SPA-ähnliche Navigation: `fetch()` → DOM-Swap von `#page-content`, History API, Head-Tags nachladen |
| `page_registry.js` | Lebenszyklusmanagement: `initPage()` / `destroyCurrent()` je nach `data-page-id` |
| `app.js` | Ordner-Navigation, Dateilisten, Galerie-Rendering, Transkript-Modal |
| `audioplayer.js` | Globaler Audio-Player: Play/Pause, Timeline, Download, Minimize |
| `gallery.js` | Bild-Galerie mit Lightbox |
| `search.js` | Suchformular, Ergebnisse, Transcript-Highlight |
| `messages.js` | Nachrichten-Tab (Markdown-Rendering via `marked.js`) |
| `calendar.js` | Kalender-Tab (CRUD, Excel-Import) |
| `general.js` | Admin-Dropdown-Repositionierung, Card-Collapse |
| `functions.js` | `escapeHtml()`, `sanitizeHtml()` – werden früh geladen |
| `dashboard.js` / `connections.js` / `file_access.js` | Admin-Analytics-Seiten |
| `folder_secret_config_editor.js` | Freigabe-Editor |
| `search_db_analyzer.js` | Suchindex-Analyse |
| `sw.js` | Service Worker (PWA-Manifest vorhanden) |

**Navigationsmodell:** Links mit `data-ajax-nav` werden vom Page Router abgefangen. Bei Fehler fällt er auf `window.location.href` zurück. Seiten-spezifische Ressourcen werden über `data-page-head`-Attribute im `<head>` nachgeladen und beim Verlassen der Seite wieder entfernt.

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
├── Image: python:3.11-slim
├── Volumes:
│    ├── ./ → /app          (App-Quellcode)
│    └── /mnt → /mnt        (Medien, rshared bind-mount)
├── Command:
│    ├── Production: gunicorn -w 1 -k eventlet -b 0.0.0.0:5000
│    └── Development: flask run --reload (eventlet deaktiviert)
└── Labels: Traefik HTTP→HTTPS + TLS (Let's Encrypt)

Netzwerk: externes Docker-Netzwerk "traefik"
```

**Abhängigkeiten** werden beim Container-Start via `pip install -r requirements.txt` installiert (kein Build-Step). In Production wird `eventlet.monkey_patch()` vor allen anderen Imports ausgeführt.

---

## Verbesserungsvorschläge

Die folgenden Punkte sind Schwächen in der aktuellen Implementierung, die behoben werden sollten.

### 1. Sicherheit: Secrets in der Konfigurationsdatei

**Problem:** `SECRET_KEY`, `ADMIN_KEY` und `SALT` stehen als Klartext in `app_config.json`, die im Container-Verzeichnis liegt und versioniert werden kann.

**Empfehlung:** Werte in Umgebungsvariablen oder Docker Secrets auslagern. `app_config.json` sollte Platzhalter enthalten und nie im Git-Repository landen (`.gitignore`-Eintrag ergänzen).

### 2. Datenbank: Shared SQLite-Verbindungen

**Problem:** `access_log.db` und `search.db` werden als einfache module-level `sqlite3.connect()`-Objekte angelegt (`check_same_thread=False`). Unter Last (mehrere Gunicorn-Worker oder gleichzeitige Eventlet-Coroutinen) drohen Write-Konflikte und `database is locked`-Fehler.

**Empfehlung:** WAL-Mode aktivieren (`PRAGMA journal_mode=WAL`) oder Connection-Pooling per `threading.local()` / SQLAlchemy verwenden.

### 3. Performance: Einzelner Gunicorn-Worker

**Problem:** Die `docker-compose.yml` startet Gunicorn mit `-w 1`. Alle Anfragen laufen sequenziell durch einen Worker (nur Eventlet-Concurrency).

**Empfehlung:** Anzahl Worker konfigurierbar machen (z. B. `${GUNICORN_WORKERS:-2}`). Bei SharedMemory-Strukturen wie `_rate_limit_buckets` müsste dann auf Redis-basiertes Rate-Limiting umgestellt werden.

### 4. Kein eigener Build-Step im Container

**Problem:** `pip install -r requirements.txt` läuft bei jedem Container-Start neu. Das verlängert den Start erheblich und erfordert Internet-Zugang beim Starten.

**Empfehlung:** Ein eigenes `Dockerfile` erstellen, das Abhängigkeiten beim Image-Build installiert. Das Docker-Image sollte versioniert und in einer Registry gespeichert werden.

### 5. Rate-Limiting ist nicht persistent

**Problem:** `_rate_limit_buckets` ist eine In-Memory-Datenstruktur. Sie wird bei jedem Neustart zurückgesetzt und funktioniert nicht über mehrere Worker hinweg.

**Empfehlung:** Für produktiven Einsatz Redis als Rate-Limit-Backend verwenden (z. B. `flask-limiter` mit Redis-Storage).

### 6. Frontend: Alle JS-Dateien auf jeder Seite geladen

**Problem:** `base.html` lädt alle JavaScript-Module (`gallery.js`, `calendar.js`, `connections.js`, `dashboard.js` usw.) auf jeder Seite, auch wenn sie nicht benötigt werden.

**Empfehlung:** Code-Splitting: Seiten-spezifische Module nur über `data-page-head` nachladen (der Mechanismus existiert bereits für CSS und einige Skripte – konsequent ausbauen).

### 7. Kein Dark Mode

**Problem:** `theme.css` enthält eine auskommentierte alternative Farbpalette, aber kein `@media (prefers-color-scheme: dark)`.

**Empfehlung:** CSS Custom Properties sind bereits vollständig genutzt – ein Dark-Mode-Stylesheet wäre mit minimalem Aufwand realisierbar.

### 8. Manifest / PWA unvollständig

**Problem:** `manifest.json` und `sw.js` sind vorhanden, aber der Service Worker hat keinen Caching-Eintrag für Offline-Betrieb. Das PWA-Feature ist damit nur deklarativ, ohne Funktion.

**Empfehlung:** Service Worker mit Precache-Strategie für die Shell (HTML/CSS/JS) ergänzen oder `sw.js` entfernen, wenn kein Offline-Betrieb geplant ist.

### 9. Fehlendes `.env.example`

**Problem:** Die Anwendung erwartet Umgebungsvariablen (`CONTAINER_NAME`, `HOST_RULE`, `APP_ENV`), aber es gibt keine dokumentierte `.env`-Vorlage im Repo-Root.

**Empfehlung:** `.env.example` aus den `example_config_files/` befüllen und in der README referenzieren.

### 10. Transkript-Suche ohne FTS5

**Problem:** Die Volltext-Suche läuft über `LIKE '%word%'`-Bedingungen auf dem `transcript`-Feld. Bei großen Transkript-Datenmengen ist das sehr langsam.

**Empfehlung:** SQLite FTS5-Extension verwenden (`CREATE VIRTUAL TABLE files_fts USING fts5(...)`). Das würde Suchen um mehrere Größenordnungen beschleunigen.

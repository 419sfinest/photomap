# Field Photo Map (prototype)

Throwaway web app for a construction QC photo-mapping demo. Upload field photos from a phone or laptop, read GPS from EXIF, plot pins on a Leaflet / OpenStreetMap map, skip duplicate uploads, and export a KMZ (Google Earth) plus a simple PDF report.

This is a demo, not a production product. Storage is a temp directory; there is no login, no database, and no persistence guarantee.

## Architecture (short)

A single Flask process (`app.py`) serves a one-page UI (`templates/index.html` + `static/`) and a handful of JSON / file endpoints. Each browser gets a session cookie that maps to a folder under `PHOTOMAP_DATA_DIR` (default `/tmp/photomap`). Uploaded images are decoded with Pillow (HEIC via pillow-heif when available), EXIF GPS and `DateTimeOriginal` are extracted, the photo is resized and saved as JPEG plus a thumbnail, and metadata is appended to `manifest.json`. The map is Leaflet loaded from a CDN with OSM tiles — no API key. After orientation correction and resize, a small coordinate (or “No GPS”) and date watermark is baked into the stored JPEG so map popups, thumbnails, KMZ images, and the PDF all show it; GPS EXIF is written back onto that JPEG. Each photo can also store a short text note (saved on the session, shown in the sidebar and popup, and included in PDF/KMZ — not burned into the image). KMZ is a zip of `doc.kml` plus uniquely named images (to avoid the common KMZ filename-collision bug where every pin shows the same `image.jpg`). PDF is generated with fpdf2.

```
phone / laptop  →  POST /api/upload  →  /tmp/photomap/sessions/<id>/
                                         files/<uuid>.jpg
                                         files/<uuid>_thumb.jpg
                                         manifest.json
UI  ←  GET /api/photos  +  Leaflet/OSM
KMZ/PDF  ←  GET /api/export/kmz | /api/export/pdf
```

## How to run locally

```bash
cd photomap
python3 -m venv venv
source venv/bin/activate
pip install -r requirements.txt
export PHOTOMAP_DATA_DIR=/tmp/photomap
python app.py
```

Open http://127.0.0.1:5000

`python app.py` binds to 127.0.0.1 with the debugger off. To try the page from a phone on the same network (debugger still off):

```bash
HOST=0.0.0.0 PHOTOMAP_DATA_DIR=/tmp/photomap python app.py
```

Or with gunicorn (closer to a host):

```bash
PHOTOMAP_DATA_DIR=/tmp/photomap gunicorn -b 0.0.0.0:5000 --workers 1 --threads 4 app:app
```

Generate a tiny set of test JPEGs (three with GPS, one without, plus a duplicate):

```bash
python scripts/generate_test_photos.py --out /tmp/photomap-testdata
```

## API

| Method | Path | Purpose |
|--------|------|---------|
| GET | `/` | Upload + map page |
| GET | `/health` | Liveness + whether HEIC is enabled |
| POST | `/api/upload` | Multipart field `photos` (multiple files). Camera captures also send `source=camera`, `device_lat`, `device_lon`, `device_accuracy`, and `captured_at` (ISO-8601 with offset). EXIF GPS wins when present; otherwise validated device coordinates are written into the stored JPEG. |
| GET | `/api/photos` | Session photo JSON |
| GET | `/api/photos/<id>/image` | JPEG (`?size=thumb` for thumbnail) |
| GET | `/api/export/kmz` | Download KMZ |
| GET | `/api/export/pdf` | Download PDF report |
| POST | `/api/photos/<id>/notes` | Save a per-photo note (JSON `{ "notes": "..." }`, max 1000 characters) |
| POST | `/api/clear` | Wipe this session and start a new one |

Dedupe: a file is skipped if its SHA-256 was already ingested, or if the same filename + EXIF timestamp **and** latitude/longitude are already in the session (so two `IMG_0001.jpg` shots from different sites are both kept). The upload response reports `duplicates_skipped` and a short reason for each skip. The web UI uploads one file per request and shows a per-file status line.

## Deploy notes (free host)

**Recommended: Render (free web service).** Flask needs a long-running process and a writable temp dir; Render fits that. This repo includes:

- `Procfile` — `gunicorn -b 0.0.0.0:$PORT --workers 1 --threads 4 --timeout 120 app:app`
- `render.yaml` — Python service, `SECRET_KEY` generated, `SESSION_COOKIE_SECURE=true`, `PHOTOMAP_DATA_DIR=/tmp/photomap`
- `runtime.txt` — Heroku-style `python-3.12.8` pin (Render **ignores** this file)
- `.python-version` — `3.12.8` (Render reads this if `PYTHON_VERSION` is unset)
- `PYTHON_VERSION=3.12.8` is also set in `render.yaml` (highest precedence on Render)

One worker is intentional: session files live on local disk and are not shared across machines. `/tmp` on a free host is wiped on restart and may be evicted under memory pressure.

Environment variables:

| Variable | Default | Meaning |
|----------|---------|---------|
| `PHOTOMAP_DATA_DIR` | `/tmp/photomap` | Where sessions and JPEGs are written |
| `SECRET_KEY` | auto-generated file in the data dir | Flask session signing |
| `SESSION_COOKIE_SECURE` | off | Set `true` on HTTPS |
| `MAX_CONTENT_LENGTH` | 64MB | Max request body (one photo per request from the UI) |
| `PORT` | 5000 | Bind port |
| `HOST` | 127.0.0.1 | Bind address for `python app.py` (use `0.0.0.0` for phone testing) |
| `FLASK_DEBUG` | off | Set `1` only if you need the Werkzeug debugger (do not use on a shared network) |
| `BRAND_NAME` | WireWorx | App name shown in the page title and header |
| `PDF_HEADER` | (empty) | Optional text in the PDF header bar; if unset, the bar uses the report title only (`Field Photo QC Report`) |

**Vercel / Netlify are a poor fit.** Vercel serverless has a read-only filesystem except `/tmp`, a ~4.5MB request body limit (typical phone JPEGs can exceed that, even more so for a multi-file drop), short timeouts, and no sticky in-memory session. A static host like Netlify cannot run this Flask app at all without a separate API. No `vercel.json` is included on purpose — use Render (or Fly.io / Railway) instead.

If you later must run under a tight request-size limit, upload one photo per request and/or shrink JPEGs on the device *without* stripping EXIF (a canvas resize in the browser drops GPS — do not do that unless you copy EXIF back).

## Known limitations

- Demo only: no authentication, no multi-user project model, no durable storage.
- Duplicate detection is exact content hash, or the same filename + EXIF timestamp + coordinates — not perceptual. An original + a watermarked stamp-app copy, or an HEIC + JPEG pair of the same shot, will both appear.
- Photos with no GPS (share sheets, email, Location off) are listed in the sidebar and in the PDF, and noted in `no_gps.txt` inside the KMZ; they are not pinned.
- `(0, 0)` coordinates are treated as missing GPS.
- Images are resized server-side to a 2000px max edge; original files are not kept.
- HEIC/HEIF is supported when `pillow-heif` installs (it is in `requirements.txt`). If the host lacks libheif, convert iPhone photos to JPEG first.
- The map needs internet access for OSM tiles and the Leaflet CDN.
- Default upload cap is 64MB per request (the UI sends one photo per request).
- KMZ descriptions use HTML `<img>` tags, which Google Earth understands; other KML clients may not show the picture.
- Not a substitute for a field app with offline capture (CompanyCam, SiteCam, Solocator, etc.).

## Project layout

```
app.py                  Flask app, EXIF, dedupe, KMZ, PDF
requirements.txt
templates/index.html
static/style.css
static/app.js
scripts/generate_test_photos.py
fonts/DejaVuSans.ttf   Watermark typeface (bundled)
Procfile / render.yaml / runtime.txt / .python-version
```

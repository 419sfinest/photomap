"""Field Photo Map — throwaway Flask prototype for construction QC photo mapping."""

from __future__ import annotations

import hashlib
import io
import json
import math
import os
import re
import threading
import uuid
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from xml.sax.saxutils import escape as xml_escape

import piexif
from flask import (
    Flask,
    jsonify,
    render_template,
    request,
    send_file,
    session,
)
from PIL import Image, ImageDraw, ImageFont, ImageOps, ExifTags, UnidentifiedImageError
from werkzeug.exceptions import RequestEntityTooLarge
from werkzeug.middleware.proxy_fix import ProxyFix
from werkzeug.utils import secure_filename

# Optional HEIC / HEIF support (iPhone default camera format).
try:
    from pillow_heif import register_heif_opener

    register_heif_opener()
    HEIC_SUPPORTED = True
except Exception:
    HEIC_SUPPORTED = False

DATA_DIR = Path(os.environ.get("PHOTOMAP_DATA_DIR", "/tmp/photomap")).resolve()
BRAND_NAME = os.environ.get("BRAND_NAME", "WireWorx").strip() or "WireWorx"
PDF_HEADER = os.environ.get("PDF_HEADER", "").strip()
PDF_TITLE = "Field Photo QC Report"
APP_DIR = Path(__file__).resolve().parent
BUNDLED_FONT = APP_DIR / "fonts" / "DejaVuSans.ttf"
NOTES_MAX_LEN = 1000
WATERMARK_FONT_RATIO = 0.028
WATERMARK_FONT_MIN = 14
MAX_IMAGE_EDGE = 2000
THUMB_EDGE = 400
JPEG_QUALITY = 85
MAX_IMAGE_PIXELS = 60_000_000
Image.MAX_IMAGE_PIXELS = MAX_IMAGE_PIXELS
PROCESS_SLOTS = threading.Semaphore(2)
ALLOWED_EXTENSIONS = {".jpg", ".jpeg", ".png", ".tif", ".tiff", ".webp", ".heic", ".heif"}
if not HEIC_SUPPORTED:
    ALLOWED_EXTENSIONS -= {".heic", ".heif"}

IFD_EXIF = getattr(ExifTags, "IFD", None)
EXIF_IFD_TAG = getattr(IFD_EXIF, "Exif", 0x8769) if IFD_EXIF else 0x8769
GPS_IFD_TAG = getattr(IFD_EXIF, "GPSInfo", 0x8825) if IFD_EXIF else 0x8825

CTRL_CHARS = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")


def _asset_version() -> str:
    """Query-string cache buster for /static assets (?v=...)."""
    for key in ("RENDER_GIT_COMMIT", "SOURCE_VERSION", "PHOTOMAP_ASSET_VERSION"):
        val = (os.environ.get(key) or "").strip()
        if val:
            return val[:12]
    stamps = []
    for rel in ("static/app.js", "static/style.css", "templates/index.html"):
        path = APP_DIR / rel
        if path.exists():
            stamps.append(str(int(path.stat().st_mtime)))
    return "-".join(stamps) or "dev"


ASSET_VERSION = _asset_version()


DEJAVU_REG = Path("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf")
DEJAVU_BOLD = Path("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf")
NOTO_REG = Path("/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc")
NOTO_BOLD = Path("/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc")


def _secure_path(path: Path, mode: int) -> None:
    try:
        os.chmod(path, mode)
    except OSError:
        pass


def _read_or_create_secret() -> str:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    _secure_path(DATA_DIR, 0o700)
    path = DATA_DIR / "secret_key"
    if path.exists():
        _secure_path(path, 0o600)
        return path.read_text(encoding="utf-8").strip()
    value = uuid.uuid4().hex + uuid.uuid4().hex
    path.write_text(value, encoding="utf-8")
    _secure_path(path, 0o600)
    return value


app = Flask(__name__)
app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1)
app.config["MAX_CONTENT_LENGTH"] = int(os.environ.get("MAX_CONTENT_LENGTH", 64 * 1024 * 1024))
app.config["SECRET_KEY"] = os.environ.get("SECRET_KEY") or _read_or_create_secret()
app.config["SESSION_COOKIE_HTTPONLY"] = True
app.config["SESSION_COOKIE_SAMESITE"] = "Lax"
app.config["SESSION_COOKIE_SECURE"] = os.environ.get("SESSION_COOKIE_SECURE", "").lower() in {
    "1",
    "true",
    "yes",
}


# ---------------------------------------------------------------------------
# Session storage (temp dir + manifest.json — no database)
# ---------------------------------------------------------------------------

_locks: dict[str, threading.Lock] = {}
_locks_guard = threading.Lock()


def _session_id() -> str:
    sid = session.get("sid")
    if not sid or not re.fullmatch(r"[0-9a-f]{32}", str(sid)):
        sid = uuid.uuid4().hex
        session["sid"] = sid
    return sid


def _sess_lock() -> threading.Lock:
    sid = _session_id()
    with _locks_guard:
        return _locks.setdefault(sid, threading.Lock())


def session_dir(create: bool = True) -> Path:
    path = DATA_DIR / "sessions" / _session_id()
    if create:
        path.mkdir(parents=True, exist_ok=True)
        (path / "files").mkdir(exist_ok=True)
    return path


def manifest_path(create: bool = False) -> Path:
    return session_dir(create=create) / "manifest.json"


def load_manifest() -> dict:
    path = manifest_path(create=False)
    if not path.exists():
        return {"photos": [], "seen_keys": [], "seen_hashes": []}
    with path.open(encoding="utf-8") as fh:
        data = json.load(fh)
    data.setdefault("photos", [])
    data.setdefault("seen_keys", [])
    data.setdefault("seen_hashes", [])
    return data


def save_manifest(data: dict) -> None:
    path = manifest_path(create=True)
    tmp = path.with_name(f"manifest.{uuid.uuid4().hex}.tmp")
    try:
        tmp.write_text(json.dumps(data, indent=2), encoding="utf-8")
        tmp.replace(path)
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass


def photo_file(photo_id: str, kind: str = "full") -> Path:
    suffix = ".jpg" if kind == "full" else "_thumb.jpg"
    return session_dir(create=False) / "files" / f"{photo_id}{suffix}"


def sorted_photos(photos: list[dict]) -> list[dict]:
    def key(p: dict):
        ts = p.get("timestamp") or ""
        return (ts == "", ts, p.get("uploaded_at") or "", p.get("filename") or "")

    return sorted(photos, key=key)


def counts_of(photos: list[dict]) -> dict:
    return {
        "total": len(photos),
        "with_gps": sum(1 for p in photos if p.get("has_gps")),
        "no_gps": sum(1 for p in photos if not p.get("has_gps")),
    }


# ---------------------------------------------------------------------------
# Text / timestamp helpers
# ---------------------------------------------------------------------------

def sanitize_text(value) -> str:
    if value is None:
        return ""
    return CTRL_CHARS.sub("", str(value))


def format_timestamp(ts: str | None) -> str | None:
    if not ts:
        return None
    ts = sanitize_text(ts).strip()
    match = re.match(r"^(\d{4}):(\d{2}):(\d{2})[ T](\d{2}):(\d{2})(?::(\d{2}))?", ts)
    if not match:
        return ts or None
    base = f"{match.group(1)}-{match.group(2)}-{match.group(3)} {match.group(4)}:{match.group(5)}"
    if match.group(6) is not None:
        return f"{base}:{match.group(6)}"
    return base


def format_timestamp_minutes(ts: str | None) -> str | None:
    """Watermark / compact date: YYYY-MM-DD HH:MM (no seconds)."""
    formatted = format_timestamp(ts)
    if not formatted:
        return None
    match = re.match(r"^(\d{4}-\d{2}-\d{2} \d{2}:\d{2})", formatted)
    return match.group(1) if match else formatted


def parse_device_coords(lat_raw, lon_raw) -> tuple[float | None, float | None]:
    """Return validated (lat, lon) or (None, None) if missing/out of range."""
    try:
        lat = float(str(lat_raw).strip())
        lon = float(str(lon_raw).strip())
    except (TypeError, ValueError, AttributeError):
        return None, None
    if not math.isfinite(lat) or not math.isfinite(lon):
        return None, None
    if not (-90 <= lat <= 90 and -180 <= lon <= 180):
        return None, None
    if lat == 0 and lon == 0:
        return None, None
    return round(lat, 7), round(lon, 7)


def parse_device_accuracy(raw) -> float | None:
    try:
        acc = float(str(raw).strip())
    except (TypeError, ValueError, AttributeError):
        return None
    if not math.isfinite(acc) or acc < 0:
        return None
    return acc


def parse_captured_at(raw) -> str | None:
    """Convert client ISO-8601 (with offset) to EXIF DateTimeOriginal text."""
    if raw is None:
        return None
    text = sanitize_text(str(raw)).strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    text = re.sub(r"([+-]\d{2})(\d{2})$", r"\1:\2", text)
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    return dt.strftime("%Y:%m:%d %H:%M:%S")


def apply_camera_fix(meta: dict, extras: dict | None) -> dict:
    """Prefer image EXIF GPS; otherwise apply validated device coordinates."""
    extras = extras or {}
    is_camera = extras.get("source") == "camera"
    if meta.get("has_gps"):
        meta["location_source"] = "exif"
        meta["device_accuracy"] = None
    elif is_camera:
        lat, lon = parse_device_coords(extras.get("device_lat"), extras.get("device_lon"))
        if lat is not None and lon is not None:
            meta["lat"] = lat
            meta["lon"] = lon
            meta["has_gps"] = True
            meta["gps_note"] = None
            meta["location_source"] = "device"
            meta["device_accuracy"] = parse_device_accuracy(extras.get("device_accuracy"))
        else:
            meta["location_source"] = None
            meta["device_accuracy"] = None
    else:
        meta["location_source"] = None
        meta["device_accuracy"] = None
    if is_camera and not meta.get("timestamp"):
        captured = parse_captured_at(extras.get("captured_at"))
        if captured:
            meta["timestamp"] = captured
    return meta


def format_accuracy_m(acc) -> str | None:
    if acc is None:
        return None
    try:
        acc = float(acc)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(acc) or acc < 0:
        return None
    if acc >= 10 or abs(acc - round(acc)) < 0.05:
        return str(int(round(acc)))
    return f"{acc:.1f}"


def format_device_gps_label(photo: dict) -> str | None:
    if photo.get("location_source") != "device":
        return None
    meters = format_accuracy_m(photo.get("device_accuracy"))
    if meters is None:
        return "GPS from device"
    return f"GPS from device +/- {meters} m"


def normalize_notes(value) -> str:
    if value is None:
        return ""
    text = str(value).replace("\r\n", "\n").replace("\r", "\n")
    text = CTRL_CHARS.sub("", text)
    return text[:NOTES_MAX_LEN]


def xml_text(value: str) -> str:
    return xml_escape(sanitize_text(value), {"\"": "&quot;", "'": "&apos;"})


# ---------------------------------------------------------------------------
# EXIF / GPS
# ---------------------------------------------------------------------------

def _to_float(value) -> float | None:
    if value is None:
        return None
    if hasattr(value, "numerator") and hasattr(value, "denominator"):
        if value.denominator == 0:
            return None
        return float(value.numerator) / float(value.denominator)
    if isinstance(value, tuple) and len(value) == 2 and not isinstance(value[0], (tuple, list)):
        denom = float(value[1])
        return None if denom == 0 else float(value[0]) / denom
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, bytes):
        try:
            return float(value.decode("ascii", errors="ignore").strip())
        except ValueError:
            return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _ref_letter(ref) -> str | None:
    if ref is None or ref == b"" or ref == "":
        return None
    if isinstance(ref, bytes):
        ref = ref.decode("ascii", errors="ignore")
    letter = sanitize_text(str(ref)).strip().upper()[:1]
    return letter if letter in {"N", "S", "E", "W"} else None


def _dms_to_decimal(dms, ref) -> tuple[float | None, str | None]:
    """Return (decimal_degrees, error_note). error_note is set when parsing fails."""
    letter = _ref_letter(ref)
    if letter is None:
        return None, "missing hemisphere ref"
    if dms is None:
        return None, "GPS tags unreadable"
    if isinstance(dms, (int, float)):
        degrees = float(dms)
    else:
        try:
            parts = list(dms)
        except TypeError:
            return None, "GPS tags unreadable"
        if len(parts) == 1:
            degrees = _to_float(parts[0])
            if degrees is None:
                return None, "GPS tags unreadable"
        elif len(parts) >= 3:
            d, m, s = _to_float(parts[0]), _to_float(parts[1]), _to_float(parts[2])
            if None in (d, m, s):
                return None, "GPS tags unreadable"
            if m < 0 or m >= 60 or s < 0 or s >= 60:
                return None, "invalid DMS"
            degrees = d + m / 60.0 + s / 3600.0
        elif len(parts) == 2:
            d, m = _to_float(parts[0]), _to_float(parts[1])
            if None in (d, m):
                return None, "GPS tags unreadable"
            if m < 0 or m >= 60:
                return None, "invalid DMS"
            degrees = d + m / 60.0
        else:
            return None, "GPS tags unreadable"
    if letter in {"S", "W"}:
        degrees = -abs(degrees)
    else:
        degrees = abs(degrees)
    return degrees, None


def _decode_exif_text(value) -> str | None:
    if value is None:
        return None
    if isinstance(value, bytes):
        value = value.split(b"\x00", 1)[0].decode("utf-8", errors="replace")
    value = sanitize_text(str(value)).strip()
    return value or None


def extract_exif(img: Image.Image) -> dict:
    """Return {lat, lon, timestamp, has_gps, gps_note} from a Pillow image."""
    result = {
        "lat": None,
        "lon": None,
        "timestamp": None,
        "has_gps": False,
        "gps_note": "no GPS tags",
    }
    try:
        exif = img.getexif()
    except Exception:
        result["gps_note"] = "GPS tags unreadable"
        return result
    if not exif:
        return result

    timestamp = None
    try:
        exif_ifd = exif.get_ifd(EXIF_IFD_TAG)
    except Exception:
        exif_ifd = {}
    if exif_ifd:
        timestamp = _decode_exif_text(exif_ifd.get(0x9003) or exif_ifd.get(0x9004))
    if not timestamp:
        timestamp = _decode_exif_text(exif.get(0x0132) or exif.get(306))
    result["timestamp"] = timestamp

    try:
        gps = exif.get_ifd(GPS_IFD_TAG)
    except Exception:
        result["gps_note"] = "GPS tags unreadable"
        return result
    if not gps:
        raw = exif.get(0x8825)
        if isinstance(raw, dict):
            gps = raw
    if not gps:
        return result

    def g(tag_id, name):
        if tag_id in gps:
            return gps[tag_id]
        return gps.get(name)

    lat_ref, lon_ref = g(1, "GPSLatitudeRef"), g(3, "GPSLongitudeRef")
    lat_dms, lon_dms = g(2, "GPSLatitude"), g(4, "GPSLongitude")
    # Refs present but values truncated/absent (e.g. malformed-gps.jpg) is not a missing-ref case.
    if lat_dms is None or lon_dms is None:
        result["gps_note"] = "missing coordinates"
        return result
    if _ref_letter(lat_ref) is None or _ref_letter(lon_ref) is None:
        result["gps_note"] = "missing hemisphere ref"
        return result

    lat, lat_err = _dms_to_decimal(lat_dms, lat_ref)
    if lat_err:
        result["gps_note"] = lat_err
        return result
    lon, lon_err = _dms_to_decimal(lon_dms, lon_ref)
    if lon_err:
        result["gps_note"] = lon_err
        return result
    if lat is None or lon is None:
        result["gps_note"] = "GPS tags unreadable"
        return result
    if not (-90 <= lat <= 90 and -180 <= lon <= 180):
        result["gps_note"] = "out of range"
        return result
    # (0, 0) is almost never a real job-site coordinate — treat as missing.
    if lat == 0 and lon == 0:
        result["gps_note"] = "0,0 ignored"
        return result
    result["lat"] = round(lat, 7)
    result["lon"] = round(lon, 7)
    result["has_gps"] = True
    result["gps_note"] = None
    return result


def _decimal_to_dms_rational(dec: float):
    dec = abs(dec)
    degrees = int(dec)
    minutes_f = (dec - degrees) * 60
    minutes = int(minutes_f)
    seconds = (minutes_f - minutes) * 60
    return ((degrees, 1), (minutes, 1), (int(round(seconds * 10000)), 10000))


def build_jpeg_exif(meta: dict) -> bytes | None:
    """Write GPS + DateTimeOriginal back onto saved JPEGs so KMZ files stay geotagged."""
    zeroth = {piexif.ImageIFD.Make: "PhotoMap", piexif.ImageIFD.Software: "PhotoMap prototype"}
    exif_ifd: dict = {}
    gps_ifd: dict = {}
    if meta.get("timestamp"):
        ts = sanitize_text(meta["timestamp"])[:19]
        zeroth[piexif.ImageIFD.DateTime] = ts
        exif_ifd[piexif.ExifIFD.DateTimeOriginal] = ts
        exif_ifd[piexif.ExifIFD.DateTimeDigitized] = ts
    if meta.get("has_gps"):
        lat, lon = meta["lat"], meta["lon"]
        gps_ifd[piexif.GPSIFD.GPSLatitudeRef] = "N" if lat >= 0 else "S"
        gps_ifd[piexif.GPSIFD.GPSLatitude] = _decimal_to_dms_rational(lat)
        gps_ifd[piexif.GPSIFD.GPSLongitudeRef] = "E" if lon >= 0 else "W"
        gps_ifd[piexif.GPSIFD.GPSLongitude] = _decimal_to_dms_rational(lon)
        gps_ifd[piexif.GPSIFD.GPSVersionID] = (2, 3, 0, 0)
        acc = parse_device_accuracy(meta.get("device_accuracy"))
        if meta.get("location_source") == "device" and acc is not None:
            gps_ifd[piexif.GPSIFD.GPSHPositioningError] = (int(round(acc * 100)), 100)
    try:
        return piexif.dump({"0th": zeroth, "Exif": exif_ifd, "GPS": gps_ifd})
    except Exception:
        return None


# ---------------------------------------------------------------------------
# Image ingest + dedupe
# ---------------------------------------------------------------------------

def file_sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def normalize_filename(name: str) -> str:
    name = Path(name or "photo.jpg").name
    return name.strip().casefold()


def dedupe_key(filename: str, timestamp: str | None, lat, lon) -> str | None:
    # No-GPS photos (iOS often names every pick image.jpeg) must not collapse on
    # filename+timestamp; SHA-256 is the only safe key when coordinates are absent.
    if not timestamp or lat is None or lon is None:
        return None
    return f"{normalize_filename(filename)}|{timestamp}|{lat}|{lon}"


def _composite_on_white(img: Image.Image) -> Image.Image:
    rgba = img.convert("RGBA")
    background = Image.new("RGBA", rgba.size, (255, 255, 255, 255))
    return Image.alpha_composite(background, rgba).convert("RGB")


def _to_display_rgb(img: Image.Image) -> Image.Image:
    mode = img.mode
    if mode == "RGB":
        return img
    if mode in {"I;16", "I;16L", "I;16B", "I;16N", "I"}:
        # Scale 16-bit / integer pixels into 8-bit (a naive convert("RGB") clips e.g. 40000 to white).
        # Pillow only accepts a linear callable for mode "I".
        tmp = img.convert("I")
        tmp = tmp.point(lambda i: i / 256)
        return tmp.convert("L").convert("RGB")
    if mode in {"RGBA", "LA"}:
        return _composite_on_white(img)
    if mode == "P":
        if "transparency" in img.info:
            return _composite_on_white(img.convert("RGBA"))
        return img.convert("RGB")
    if mode == "CMYK":
        return img.convert("RGB")
    if "transparency" in img.info:
        return _composite_on_white(img.convert("RGBA"))
    if mode != "RGB":
        return img.convert("RGB")
    return img


def watermark_lines(meta: dict) -> list[str]:
    """Visible stamp lines (not including user notes)."""
    if meta.get("has_gps"):
        lines = [f"{meta['lat']:.6f}, {meta['lon']:.6f}"]
    else:
        lines = ["No GPS"]
    taken = format_timestamp_minutes(meta.get("timestamp"))
    if taken:
        lines.append(taken)
    return lines


def _load_watermark_font(size: int):
    for path in (BUNDLED_FONT, DEJAVU_REG):
        if path.exists():
            try:
                return ImageFont.truetype(str(path), size=size)
            except Exception:
                continue
    try:
        return ImageFont.load_default(size=size)
    except TypeError:
        return ImageFont.load_default()


def apply_watermark(img: Image.Image, meta: dict) -> Image.Image:
    """Bake a small corner caption into the image after orientation/resize."""
    lines = watermark_lines(meta)
    if not lines:
        return img
    width, height = img.size
    short = min(width, height)
    font_size = max(WATERMARK_FONT_MIN, int(round(short * WATERMARK_FONT_RATIO)))
    font_size = min(font_size, max(12, short // 8))
    font = _load_watermark_font(font_size)

    probe = ImageDraw.Draw(Image.new("RGB", (1, 1)))
    widths, heights, offsets = [], [], []
    for line in lines:
        left, top, right, bottom = probe.textbbox((0, 0), line, font=font)
        widths.append(right - left)
        heights.append(bottom - top)
        offsets.append((left, top))
    line_gap = max(2, int(font_size * 0.2))
    text_w = max(widths)
    text_h = sum(heights) + line_gap * (len(lines) - 1)
    pad_x = max(6, int(font_size * 0.45))
    pad_y = max(5, int(font_size * 0.35))
    margin = max(8, int(font_size * 0.55))
    box_w = min(text_w + 2 * pad_x, max(8, width - 2))
    box_h = text_h + 2 * pad_y
    x0 = margin if margin + box_w <= width else 2
    y0 = height - margin - box_h
    if y0 < 2:
        y0 = 2

    overlay = Image.new("RGBA", img.size, (0, 0, 0, 0))
    draw = ImageDraw.Draw(overlay)
    radius = max(3, font_size // 3)
    box = [x0, y0, x0 + box_w, y0 + box_h]
    try:
        draw.rounded_rectangle(box, radius=radius, fill=(0, 0, 0, 140))
    except Exception:
        draw.rectangle(box, fill=(0, 0, 0, 140))
    y = y0 + pad_y
    for line, _w, h, (left, top) in zip(lines, widths, heights, offsets):
        draw.text((x0 + pad_x - left, y - top), line, font=font, fill=(255, 255, 255, 255))
        y += h + line_gap
    return Image.alpha_composite(img.convert("RGBA"), overlay).convert("RGB")


def process_image(data: bytes, original_name: str, extras: dict | None = None) -> tuple[dict, bytes, bytes]:
    """Decode, extract EXIF, resize, watermark, return (meta, jpeg_bytes, thumb_bytes)."""
    with PROCESS_SLOTS:
        img = Image.open(io.BytesIO(data))
        width, height = img.size
        if width * height > MAX_IMAGE_PIXELS:
            raise Image.DecompressionBombError(
                f"Image is {width}x{height} ({width * height} pixels); max is {MAX_IMAGE_PIXELS}"
            )
        # Read EXIF before draft/load so GPS and orientation tags are still intact.
        meta = extract_exif(img)
        apply_camera_fix(meta, extras)
        if img.format == "JPEG":
            try:
                img.draft("RGB", (MAX_IMAGE_EDGE, MAX_IMAGE_EDGE))
            except Exception:
                pass
        img.load()
        img = ImageOps.exif_transpose(img) or img
        img = _to_display_rgb(img)

        if max(img.size) > MAX_IMAGE_EDGE:
            img.thumbnail((MAX_IMAGE_EDGE, MAX_IMAGE_EDGE), Image.Resampling.LANCZOS)

        # Stamp coordinates/date after geometry is final; EXIF is written back below.
        img = apply_watermark(img, meta)

        exif_bytes = build_jpeg_exif(meta)
        full_buf = io.BytesIO()
        save_kwargs = {"format": "JPEG", "quality": JPEG_QUALITY, "optimize": True}
        if exif_bytes:
            save_kwargs["exif"] = exif_bytes
        img.save(full_buf, **save_kwargs)

        thumb = img.copy()
        thumb.thumbnail((THUMB_EDGE, THUMB_EDGE), Image.Resampling.LANCZOS)
        thumb_buf = io.BytesIO()
        thumb.save(thumb_buf, format="JPEG", quality=80, optimize=True)

        return meta, full_buf.getvalue(), thumb_buf.getvalue()


def ingest_file(file_storage, extras: dict | None = None) -> dict:
    """Add one uploaded file to the current session. Returns a result dict."""
    original_name = file_storage.filename or "photo.jpg"
    ext = Path(original_name).suffix.lower()
    if ext == ".jpeg":
        ext = ".jpg"
    if ext not in ALLOWED_EXTENSIONS and ext:
        return {
            "status": "error",
            "filename": original_name,
            "error": f"{Path(original_name).name}: unsupported file type ({ext})",
        }
    if not HEIC_SUPPORTED and ext in {".heic", ".heif"}:
        return {
            "status": "error",
            "filename": original_name,
            "error": f"{Path(original_name).name}: HEIC is not supported in this environment",
        }

    data = file_storage.read()
    if not data:
        return {
            "status": "error",
            "filename": original_name,
            "error": f"{Path(original_name).name}: empty file",
        }

    digest = file_sha256(data)
    # Unlocked pre-check is only an optimization; the lock is authoritative.
    prelim = load_manifest()
    if digest in prelim["seen_hashes"]:
        return {
            "status": "duplicate",
            "filename": original_name,
            "reason": "Identical file content (SHA-256 match)",
        }

    try:
        meta, jpeg_bytes, thumb_bytes = process_image(data, original_name, extras=extras)
    except Image.DecompressionBombError:
        return {
            "status": "error",
            "filename": original_name,
            "error": f"{Path(original_name).name}: image is too large (max {MAX_IMAGE_PIXELS // 1_000_000} megapixels)",
        }
    except (UnidentifiedImageError, OSError, ValueError, SyntaxError) as exc:
        return {
            "status": "error",
            "filename": original_name,
            "error": f"{Path(original_name).name}: could not read image ({exc})",
        }
    except Exception as exc:
        return {
            "status": "error",
            "filename": original_name,
            "error": f"{Path(original_name).name}: could not read image ({exc})",
        }

    key = dedupe_key(original_name, meta.get("timestamp"), meta.get("lat"), meta.get("lon"))
    with _sess_lock():
        manifest = load_manifest()
        if digest in manifest["seen_hashes"]:
            return {
                "status": "duplicate",
                "filename": original_name,
                "reason": "Identical file content (SHA-256 match)",
            }
        if key and key in manifest["seen_keys"]:
            return {
                "status": "duplicate",
                "filename": original_name,
                "reason": "Same filename, EXIF timestamp, and coordinates already in this session",
            }

        photo_id = uuid.uuid4().hex
        session_dir(create=True)
        full_path = photo_file(photo_id, "full")
        thumb_path = photo_file(photo_id, "thumb")
        # photo_file uses create=False; ensure the files dir exists.
        full_path.parent.mkdir(parents=True, exist_ok=True)
        full_path.write_bytes(jpeg_bytes)
        thumb_path.write_bytes(thumb_bytes)

        safe_name = secure_filename(Path(original_name).name) or "photo.jpg"
        photo = {
            "id": photo_id,
            "filename": Path(original_name).name,
            "stored_name": safe_name,
            "timestamp": meta.get("timestamp"),
            "lat": meta.get("lat"),
            "lon": meta.get("lon"),
            "has_gps": bool(meta.get("has_gps")),
            "gps_note": meta.get("gps_note"),
            "location_source": meta.get("location_source"),
            "device_accuracy": meta.get("device_accuracy"),
            "notes": "",
            "sha256": digest,
            "uploaded_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        }
        manifest["photos"].append(photo)
        manifest["seen_hashes"].append(digest)
        if key:
            manifest["seen_keys"].append(key)
        save_manifest(manifest)
        return {"status": "ok", "photo": photo}


# ---------------------------------------------------------------------------
# KMZ / PDF export
# ---------------------------------------------------------------------------

def unique_kmz_image_name(photo: dict, used: set[str]) -> str:
    """Unique files/ names so KMZ zip members never overwrite each other."""
    stem = Path(photo.get("stored_name") or photo["filename"]).stem or "photo"
    stem = re.sub(r"[^A-Za-z0-9._-]+", "_", stem)[:40] or "photo"
    name = f"{stem}_{photo['id'][:8]}.jpg"
    if name in used:
        name = f"{photo['id']}.jpg"
    used.add(name)
    return name


def build_kmz_bytes(photos: list[dict]) -> bytes:
    photos = sorted_photos(photos)
    gps_photos = [p for p in photos if p.get("has_gps")]
    used: set[str] = set()
    placements = []
    for photo in gps_photos:
        archive_name = unique_kmz_image_name(photo, used)
        placements.append((photo, archive_name))

    kml_placemarks = []
    for photo, archive_name in placements:
        name = xml_text(photo["filename"])
        ts = xml_text(format_timestamp(photo.get("timestamp")) or "Unknown time")
        coords = f"{photo['lon']:.7f},{photo['lat']:.7f},0"
        notes = (photo.get("notes") or "").strip()
        notes_html = ""
        if notes:
            notes_html = "<br/>Notes:<br/>" + xml_text(notes).replace("\n", "<br/>")
        desc = (
            f"<![CDATA["
            f"<div><strong>{name}</strong><br/>{ts}<br/>"
            f"{photo['lat']:.6f}, {photo['lon']:.6f}"
            f"{(' — ' + xml_text(format_device_gps_label(photo))) if format_device_gps_label(photo) else ''}"
            f"{notes_html}<br/>"
            f'<img src="files/{archive_name}" width="400" alt="{name}"/></div>'
            f"]]>"
        )
        kml_placemarks.append(
            "    <Placemark>\n"
            f"      <name>{name}</name>\n"
            f"      <description>{desc}</description>\n"
            "      <Point>\n"
            f"        <coordinates>{coords}</coordinates>\n"
            "      </Point>\n"
            "    </Placemark>"
        )

    no_gps = [p for p in photos if not p.get("has_gps")]
    kml = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<kml xmlns="http://www.opengis.net/kml/2.2">\n'
        "  <Document>\n"
        f"    <name>{xml_text(BRAND_NAME)}</name>\n"
        f"    <description>{xml_text(PDF_TITLE)}</description>\n"
        + ("\n".join(kml_placemarks) + "\n" if kml_placemarks else "")
        + "  </Document>\n"
        "</kml>\n"
    )

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("doc.kml", kml)
        for photo, archive_name in placements:
            path = photo_file(photo["id"], "full")
            if path.exists():
                zf.write(path, f"files/{archive_name}")
        if no_gps:
            lines = ["Photos without GPS (not plotted):"]
            for photo in no_gps:
                note = photo.get("gps_note") or "no GPS"
                entry = (
                    f"- {sanitize_text(photo['filename'])}  "
                    f"({format_timestamp(photo.get('timestamp')) or 'no timestamp'}; {note})"
                )
                user_notes = (photo.get("notes") or "").strip()
                if user_notes:
                    entry += f"  Notes: {sanitize_text(user_notes).replace(chr(10), ' / ')}"
                lines.append(entry)
            zf.writestr("no_gps.txt", "\n".join(lines) + "\n")
    return buf.getvalue()


def _register_pdf_fonts(pdf) -> str:
    """Prefer Noto Sans CJK (Latin + CJK); fall back to DejaVu; else Helvetica."""
    if NOTO_REG.exists():
        try:
            pdf.add_font("AppSans", fname=str(NOTO_REG))
            if NOTO_BOLD.exists():
                pdf.add_font("AppSans", style="B", fname=str(NOTO_BOLD))
            else:
                pdf.add_font("AppSans", style="B", fname=str(NOTO_REG))
            return "AppSans"
        except Exception:
            pass
    if DEJAVU_REG.exists():
        try:
            pdf.add_font("AppSans", fname=str(DEJAVU_REG))
            pdf.add_font("AppSans", style="B", fname=str(DEJAVU_BOLD if DEJAVU_BOLD.exists() else DEJAVU_REG))
            return "AppSans"
        except Exception:
            pass
    return "Helvetica"


def _pdf_safe(text: str, family: str, pdf=None) -> str:
    if not text:
        return ""
    text = sanitize_text(str(text))
    if family == "Helvetica":
        return text.encode("latin-1", "replace").decode("latin-1")
    font = getattr(pdf, "current_font", None) if pdf is not None else None
    cmap = getattr(font, "cmap", None) if font is not None else None
    if cmap:
        # Replace emoji / other glyphs the active font cannot draw (Noto CJK has no emoji).
        text = "".join(ch if (ch.isspace() or ord(ch) in cmap) else "?" for ch in text)
    return text


def _pdf_wrap_ellipsis(pdf, text: str, width: float, max_lines: int | None = 2) -> list[str]:
    """Wrap text to a character-level line limit and ellipsize the last line.

    If max_lines is None, wrap the full string with no ellipsis.
    """
    if not text:
        return [""]
    lines: list[str] = []
    rest = text
    while rest and (max_lines is None or len(lines) < max_lines):
        last = max_lines is not None and len(lines) == max_lines - 1
        lo, hi, fit = 0, len(rest), 0
        while lo <= hi:
            mid = (lo + hi) // 2
            chunk = rest[:mid] + ("..." if last and mid < len(rest) else "")
            if mid == 0 or pdf.get_string_width(chunk) <= width:
                fit = mid
                lo = mid + 1
            else:
                hi = mid - 1
        if fit <= 0:
            piece = rest[0] + ("..." if last and len(rest) > 1 else "")
            lines.append(piece)
            rest = "" if last else rest[1:]
            continue
        if last and fit < len(rest):
            lines.append(rest[:fit] + "...")
            break
        lines.append(rest[:fit])
        rest = rest[fit:]
    return lines


def build_pdf_bytes(photos: list[dict]) -> bytes:
    from fpdf import FPDF

    photos = sorted_photos(photos)
    generated = datetime.now().astimezone().strftime("%B %-d, %Y %-I:%M %p %Z")
    gps_count = sum(1 for p in photos if p.get("has_gps"))
    no_gps_count = len(photos) - gps_count
    family_holder = {"name": "Helvetica"}

    class Report(FPDF):
        def header(self):
            self.set_fill_color(26, 35, 50)
            self.rect(0, 0, self.w, 18, "F")
            self.set_text_color(255, 255, 255)
            self.set_font(family_holder["name"], "B", 12)
            self.set_xy(15, 5)
            self.cell(0, 8, _pdf_safe(PDF_HEADER or PDF_TITLE, family_holder["name"], self), new_x="LMARGIN", new_y="NEXT")
            self.set_text_color(0, 0, 0)
            self.ln(6)

        def footer(self):
            self.set_y(-12)
            self.set_font(family_holder["name"], "", 8)
            self.set_text_color(90, 90, 90)
            self.cell(
                0,
                8,
                f"{PDF_TITLE}  |  Page {self.page_no()}/{{nb}}  |  Prototype - not for production",
                align="C",
            )

    pdf = Report(format="Letter", unit="mm")
    family = _register_pdf_fonts(pdf)
    family_holder["name"] = family
    pdf.alias_nb_pages()
    pdf.set_auto_page_break(auto=True, margin=18)
    pdf.add_page()
    pdf.set_font(family, "B", 18)
    pdf.cell(0, 10, PDF_TITLE, new_x="LMARGIN", new_y="NEXT")
    pdf.set_font(family, "", 11)
    pdf.set_text_color(60, 60, 60)
    pdf.cell(0, 6, _pdf_safe(f"Generated: {generated}", family, pdf), new_x="LMARGIN", new_y="NEXT")
    pdf.ln(2)
    pdf.set_text_color(0, 0, 0)
    pdf.set_font(family, "B", 11)
    pdf.cell(0, 7, "Summary", new_x="LMARGIN", new_y="NEXT")
    pdf.set_font(family, "", 11)
    pdf.cell(0, 6, f"Total photos in session: {len(photos)}", new_x="LMARGIN", new_y="NEXT")
    pdf.cell(0, 6, f"With GPS (plotted on map / KMZ): {gps_count}", new_x="LMARGIN", new_y="NEXT")
    pdf.cell(0, 6, f"Without GPS: {no_gps_count}", new_x="LMARGIN", new_y="NEXT")
    pdf.ln(4)

    if not photos:
        pdf.set_font(family, "", 11)
        pdf.cell(0, 8, "No photos have been uploaded in this session.", new_x="LMARGIN", new_y="NEXT")

    for index, photo in enumerate(photos, start=1):
        x_text = 64
        text_w = 134
        pdf.set_font(family, "B", 11)
        title = _pdf_safe(f"{index}. {photo['filename']}", family, pdf)
        name_lines = _pdf_wrap_ellipsis(pdf, title, text_w, max_lines=2)
        pdf.set_font(family, "", 9)
        user_notes = normalize_notes(photo.get("notes"))
        notes_lines: list[str] = []
        if user_notes.strip():
            notes_lines = ["Notes:"]
            for paragraph in user_notes.split("\n"):
                safe = _pdf_safe(paragraph, family, pdf)
                notes_lines.extend(_pdf_wrap_ellipsis(pdf, safe, text_w, max_lines=None) or [""])
        device_line = format_device_gps_label(photo)
        block_h = max(42, 8 + 5 * len(name_lines) + 10 + (5 if device_line else 0) + 4.5 * len(notes_lines) + 4)
        if pdf.get_y() + block_h > pdf.h - 18:
            pdf.add_page()
        y0 = pdf.get_y()
        pdf.set_draw_color(220, 220, 220)
        pdf.set_fill_color(250, 250, 248)
        pdf.rect(15, y0, 186, block_h - 2, "FD")

        thumb = photo_file(photo["id"], "thumb")
        if thumb.exists():
            try:
                with Image.open(thumb) as timg:
                    tw, th = timg.size
                max_w, max_h = 45.0, min(34.0, block_h - 8)
                if tw > 0 and th > 0:
                    scale = min(max_w / tw, max_h / th)
                    w, h = tw * scale, th * scale
                else:
                    w, h = max_w, max_h
                pdf.image(str(thumb), x=17, y=y0 + 3, w=w, h=h)
            except Exception:
                pass

        pdf.set_font(family, "B", 11)
        pdf.set_text_color(0, 0, 0)
        name_y = y0 + 4
        for line in name_lines:
            pdf.set_xy(x_text, name_y)
            pdf.cell(text_w, 5, line, new_x="LMARGIN", new_y="NEXT")
            name_y += 5
        pdf.set_xy(x_text, name_y)
        pdf.set_font(family, "", 10)
        pdf.set_text_color(40, 40, 40)
        ts = format_timestamp(photo.get("timestamp")) or "No EXIF timestamp"
        pdf.cell(text_w, 5, _pdf_safe(f"Taken: {ts}", family, pdf), new_x="LMARGIN", new_y="NEXT")
        pdf.set_x(x_text)
        if photo.get("has_gps"):
            pdf.cell(text_w, 5, f"Coordinates: {photo['lat']:.6f}, {photo['lon']:.6f}", new_x="LMARGIN", new_y="NEXT")
            if device_line:
                pdf.set_x(x_text)
                pdf.cell(text_w, 5, _pdf_safe(device_line, family, pdf), new_x="LMARGIN", new_y="NEXT")
        else:
            pdf.set_text_color(176, 70, 0)
            note = photo.get("gps_note") or "no GPS"
            pdf.cell(text_w, 5, _pdf_safe(f"Coordinates: no GPS ({note})", family, pdf), new_x="LMARGIN", new_y="NEXT")
            pdf.set_text_color(40, 40, 40)
        if notes_lines:
            pdf.set_font(family, "", 9)
            pdf.set_text_color(40, 40, 40)
            for line in notes_lines:
                pdf.set_x(x_text)
                pdf.cell(text_w, 4.5, line, new_x="LMARGIN", new_y="NEXT")
        pdf.set_xy(15, y0 + block_h)

    out = io.BytesIO()
    pdf.output(out)
    return out.getvalue()


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------

@app.route("/")
def index():
    _session_id()
    return render_template(
        "index.html",
        brand_name=BRAND_NAME,
        heic_supported=HEIC_SUPPORTED,
        asset_version=ASSET_VERSION,
    )


@app.after_request
def _no_cache_html(resp):
    """Keep phones from serving a stale shell after a new deploy."""
    ctype = resp.content_type or ""
    if ctype.startswith("text/html"):
        resp.headers["Cache-Control"] = "no-cache"
    return resp


@app.route("/health")

def health():
    return jsonify({"ok": True, "heic_supported": HEIC_SUPPORTED})


@app.errorhandler(413)
@app.errorhandler(RequestEntityTooLarge)
def too_large(_e):
    max_mb = int(app.config.get("MAX_CONTENT_LENGTH") or 0) // (1024 * 1024)
    return jsonify(
        error=f"Photo is too large (max {max_mb} MB). Try a smaller file, or upload one photo at a time."
    ), 413


@app.route("/api/photos")
def api_photos():
    photos = sorted_photos(load_manifest()["photos"])
    return jsonify(
        {
            "photos": photos,
            "counts": counts_of(photos),
            "heic_supported": HEIC_SUPPORTED,
        }
    )


@app.route("/api/upload", methods=["POST"])
def api_upload():
    files = request.files.getlist("photos") or request.files.getlist("file")
    files = [fs for fs in files if fs and (fs.filename or fs.content_type)]
    if not files:
        return jsonify({"error": "No files uploaded. Use form field 'photos'."}), 400

    extras = None
    if (request.form.get("source") or "").strip().lower() == "camera":
        extras = {
            "source": "camera",
            "device_lat": request.form.get("device_lat"),
            "device_lon": request.form.get("device_lon"),
            "device_accuracy": request.form.get("device_accuracy"),
            "captured_at": request.form.get("captured_at"),
        }

    added, duplicates, errors = [], [], []
    for fs in files:
        result = ingest_file(fs, extras=extras)
        status = result.get("status")
        if status == "ok":
            added.append(result["photo"])
        elif status == "duplicate":
            duplicates.append({"filename": result["filename"], "reason": result.get("reason")})
        else:
            errors.append({"filename": result.get("filename"), "error": result.get("error")})

    photos = sorted_photos(load_manifest()["photos"])
    return jsonify(
        {
            "added": added,
            "duplicates_skipped": len(duplicates),
            "duplicates": duplicates,
            "errors": errors,
            "photos": photos,
            "counts": counts_of(photos),
        }
    )


@app.route("/api/photos/<photo_id>/image")
def api_image(photo_id):
    if not re.fullmatch(r"[0-9a-f]{32}", photo_id):
        return jsonify({"error": "Invalid id"}), 404
    kind = "thumb" if request.args.get("size") == "thumb" else "full"
    path = photo_file(photo_id, kind)
    if not path.exists():
        return jsonify({"error": "Not found"}), 404
    return send_file(path, mimetype="image/jpeg", max_age=3600)


@app.route("/api/photos/<photo_id>/notes", methods=["POST"])
def api_photo_notes(photo_id):
    if not re.fullmatch(r"[0-9a-f]{32}", photo_id):
        return jsonify({"error": "Invalid id"}), 404
    payload = request.get_json(silent=True)
    if isinstance(payload, dict) and "notes" in payload:
        raw = payload.get("notes")
    else:
        raw = request.form.get("notes", "")
    notes = normalize_notes(raw)
    with _sess_lock():
        manifest = load_manifest()
        photo = next((item for item in manifest["photos"] if item["id"] == photo_id), None)
        if not photo:
            return jsonify({"error": "Not found"}), 404
        photo["notes"] = notes
        save_manifest(manifest)
    return jsonify({"ok": True, "id": photo_id, "notes": notes})


@app.route("/api/export/kmz")
def api_export_kmz():
    photos = load_manifest()["photos"]
    data = build_kmz_bytes(photos)
    stamp = datetime.now().strftime("%Y%m%d")
    return send_file(
        io.BytesIO(data),
        mimetype="application/vnd.google-earth.kmz",
        as_attachment=True,
        download_name=f"field-photo-qc-{stamp}.kmz",
    )


@app.route("/api/export/pdf")
def api_export_pdf():
    photos = load_manifest()["photos"]
    data = build_pdf_bytes(photos)
    stamp = datetime.now().strftime("%Y%m%d")
    return send_file(
        io.BytesIO(data),
        mimetype="application/pdf",
        as_attachment=True,
        download_name=f"field-photo-qc-{stamp}.pdf",
    )


@app.route("/api/clear", methods=["POST"])
def api_clear():
    with _sess_lock():
        path = session_dir(create=False)
        if path.exists():
            for child in sorted(path.rglob("*"), reverse=True):
                if child.is_file():
                    child.unlink()
                elif child.is_dir():
                    child.rmdir()
            try:
                path.rmdir()
            except OSError:
                pass
        session["sid"] = uuid.uuid4().hex
    return jsonify({"ok": True, "photos": [], "counts": {"total": 0, "with_gps": 0, "no_gps": 0}})


if __name__ == "__main__":
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    _secure_path(DATA_DIR, 0o700)
    port = int(os.environ.get("PORT", 5000))
    host = os.environ.get("HOST", "127.0.0.1")
    debug = os.environ.get("FLASK_DEBUG", "0") == "1"
    app.run(host=host, port=port, debug=debug)

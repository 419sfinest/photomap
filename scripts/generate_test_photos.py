#!/usr/bin/env python3
"""Create a small set of JPEGs with/without GPS EXIF for local demo tests."""

from __future__ import annotations

import argparse
import shutil
from pathlib import Path

import piexif
from PIL import Image, ImageDraw, ImageFont


def dms(dec: float):
    dec = abs(dec)
    degrees = int(dec)
    minutes_f = (dec - degrees) * 60
    minutes = int(minutes_f)
    seconds = (minutes_f - minutes) * 60
    return ((degrees, 1), (minutes, 1), (int(round(seconds * 10000)), 10000))


def draw_photo(color: tuple[int, int, int], title: str, subtitle: str) -> Image.Image:
    img = Image.new("RGB", (1600, 1200), color)
    draw = ImageDraw.Draw(img)
    draw.rectangle([40, 40, 1560, 1160], outline=(255, 255, 255), width=8)
    try:
        font_lg = ImageFont.truetype("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf", 64)
        font_sm = ImageFont.truetype("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf", 36)
    except OSError:
        font_lg = font_sm = ImageFont.load_default()
    draw.text((80, 480), title, fill=(255, 255, 255), font=font_lg)
    draw.text((80, 570), subtitle, fill=(240, 240, 240), font=font_sm)
    return img


def save_jpeg(path: Path, img: Image.Image, timestamp: str | None, lat: float | None, lon: float | None) -> None:
    zeroth = {piexif.ImageIFD.Make: "PhotoMapTest", piexif.ImageIFD.Software: "generate_test_photos"}
    exif_ifd = {}
    gps_ifd = {}
    if timestamp:
        zeroth[piexif.ImageIFD.DateTime] = timestamp
        exif_ifd[piexif.ExifIFD.DateTimeOriginal] = timestamp
        exif_ifd[piexif.ExifIFD.DateTimeDigitized] = timestamp
    if lat is not None and lon is not None:
        gps_ifd[piexif.GPSIFD.GPSVersionID] = (2, 3, 0, 0)
        gps_ifd[piexif.GPSIFD.GPSLatitudeRef] = "N" if lat >= 0 else "S"
        gps_ifd[piexif.GPSIFD.GPSLatitude] = dms(lat)
        gps_ifd[piexif.GPSIFD.GPSLongitudeRef] = "E" if lon >= 0 else "W"
        gps_ifd[piexif.GPSIFD.GPSLongitude] = dms(lon)
    exif_bytes = piexif.dump({"0th": zeroth, "Exif": exif_ifd, "GPS": gps_ifd})
    path.parent.mkdir(parents=True, exist_ok=True)
    img.save(path, "JPEG", quality=90, exif=exif_bytes)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--out",
        default=str(Path(__file__).resolve().parent.parent / "test_photos"),
        help="Output directory (default: ./test_photos, gitignored)",
    )
    args = parser.parse_args()
    out = Path(args.out)
    if out.exists():
        shutil.rmtree(out)
    out.mkdir(parents=True)

    # Tight cluster so the Leaflet map looks like a single job site.
    # Generic midwestern job-site coordinates for the demo only.
    photos = [
        {
            "name": "north_entrance.jpg",
            "color": (30, 90, 140),
            "title": "North entrance",
            "subtitle": "Job site — gate",
            "lat": 41.50000,
            "lon": -81.70000,
            "timestamp": "2026:11:15 09:14:02",
        },
        {
            "name": "trench_west.jpg",
            "color": (140, 70, 20),
            "title": "West trench",
            "subtitle": "Conduit run — looking west",
            "lat": 41.50018,
            "lon": -81.69972,
            "timestamp": "2026:11:15 09:22:41",
        },
        {
            "name": "panel_south.jpg",
            "color": (20, 110, 70),
            "title": "South panel",
            "subtitle": "Gear install complete",
            "lat": 41.49986,
            "lon": -81.70025,
            "timestamp": "2026:11:15 10:03:18",
        },
        {
            "name": "shop_copy_no_gps.jpg",
            "color": (90, 90, 90),
            "title": "Shop copy",
            "subtitle": "Emailed photo — GPS stripped",
            "lat": None,
            "lon": None,
            "timestamp": "2026:11:15 11:40:00",
        },
    ]

    for spec in photos:
        img = draw_photo(spec["color"], spec["title"], spec["subtitle"])
        save_jpeg(out / spec["name"], img, spec["timestamp"], spec["lat"], spec["lon"])

    # Identical re-upload of the first photo (same filename + bytes + timestamp).
    shutil.copy2(out / "north_entrance.jpg", out / "north_entrance_duplicate.jpg")
    # And an exact same-name copy in a subfolder isn't needed; the curl test
    # can POST north_entrance.jpg twice. Keep an identical-content copy too.
    shutil.copy2(out / "north_entrance.jpg", out / "north_entrance.jpg.copy")

    print(f"Wrote test photos to {out}")
    for path in sorted(out.iterdir()):
        print(f"  {path.name}  ({path.stat().st_size} bytes)")


if __name__ == "__main__":
    main()

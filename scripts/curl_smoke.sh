#!/usr/bin/env bash
# Quick local smoke test: generate photos, upload, check JSON / KMZ / PDF.
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
BASE="${BASE:-http://127.0.0.1:5000}"
PHOTOS="${PHOTOS:-/tmp/photomap-testdata}"
OUT="${OUT:-/tmp/photomap-test-output}"
JAR="$OUT/smoke-cookies.txt"
mkdir -p "$OUT"
rm -f "$JAR"

if [[ ! -f "$PHOTOS/north_entrance.jpg" ]]; then
  "$ROOT/venv/bin/python" "$ROOT/scripts/generate_test_photos.py" --out "$PHOTOS"
fi

curl -sS -c "$JAR" -b "$JAR" "$BASE/health" | grep -q '"ok":true'
curl -sS -c "$JAR" -b "$JAR" -X POST "$BASE/api/upload" \
  -F "photos=@$PHOTOS/north_entrance.jpg" \
  -F "photos=@$PHOTOS/trench_west.jpg" \
  -F "photos=@$PHOTOS/panel_south.jpg" \
  -F "photos=@$PHOTOS/shop_copy_no_gps.jpg" \
  -F "photos=@$PHOTOS/north_entrance_duplicate.jpg" \
  -o "$OUT/upload.json"
python3 -c "import json,sys; d=json.load(open('$OUT/upload.json')); assert d['counts']['total']==4 and d['duplicates_skipped']>=1, d; print('upload ok', d['counts'], 'skipped', d['duplicates_skipped'])"

curl -sS -c "$JAR" -b "$JAR" -o "$OUT/field-photo-qc.kmz" "$BASE/api/export/kmz"
python3 -c "import zipfile; z=zipfile.ZipFile('$OUT/field-photo-qc.kmz'); n=z.namelist(); assert 'doc.kml' in n; assert sum(1 for x in n if x.startswith('files/'))==3; print('kmz ok', n)"

curl -sS -c "$JAR" -b "$JAR" -o "$OUT/field-photo-qc.pdf" "$BASE/api/export/pdf"
pdftotext "$OUT/field-photo-qc.pdf" - | grep -q "Field Photo QC Report"
pdftotext "$OUT/field-photo-qc.pdf" - | grep -q "no GPS"
echo "pdf ok"
echo "SMOKE PASSED"

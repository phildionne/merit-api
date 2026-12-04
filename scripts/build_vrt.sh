#!/usr/bin/env bash
set -euo pipefail

base_dir="$(cd "$(dirname "$0")/.." && pwd)"

cog_dir="$base_dir/data/canada/elv/cog"
output_vrt="$base_dir/data/mosaic/canada_elv.vrt"
force="${FORCE:-0}"

bbox_min_lon="${BBOX_MIN_LON:--82}"
bbox_min_lat="${BBOX_MIN_LAT:-43}"
bbox_max_lon="${BBOX_MAX_LON:--51}"
bbox_max_lat="${BBOX_MAX_LAT:-63}"

shopt -s nullglob
cogs=("$cog_dir"/*.tif "$cog_dir"/*.tiff)
shopt -u nullglob

if [ "${#cogs[@]}" -eq 0 ]; then
  echo "No COGs found in $cog_dir" >&2
  exit 1
fi

mkdir -p "$(dirname "$output_vrt")"

needs_rebuild=1
if [ "$force" != "1" ] && [ -f "$output_vrt" ]; then
  newer_count="$(find "$cog_dir" -maxdepth 1 -type f \( -iname "*.tif" -o -iname "*.tiff" \) -newer "$output_vrt" | wc -l | tr -d ' ')"
  if [ "$newer_count" -eq 0 ]; then
    needs_rebuild=0
  fi
fi

if [ "$needs_rebuild" -eq 0 ]; then
  echo "Up to date: $output_vrt"
  exit 0
fi

tmp_list="$(mktemp)"
tmp_vrt="$(mktemp "$(dirname "$output_vrt")/.elv.vrt.tmp.XXXXXX")"
cleanup() {
  rm -f "$tmp_list" "$tmp_vrt"
}
trap cleanup EXIT

python3 - <<'PY' "$output_vrt" "${cogs[@]}" > "$tmp_list"
import os
import sys

vrt_path = sys.argv[1]
sources = sorted(sys.argv[2:])
base_dir = os.path.dirname(vrt_path)

for src in sources:
    print(os.path.relpath(src, start=base_dir))
PY

# Clipped tiles cover only their overlap with the region, so pin the mosaic to the full region
# snapped to the tile grid, as when every clip was padded to the region.
mosaic_extent="$(
  python3 "$base_dir/scripts/raster_window.py" region-grid "${cogs[0]}" \
    "$bbox_min_lon" "$bbox_min_lat" "$bbox_max_lon" "$bbox_max_lat"
)"
read -r te_min_x te_min_y te_max_x te_max_y tr_x tr_y <<<"$mosaic_extent"

echo "Building VRT: $output_vrt"
(cd "$(dirname "$output_vrt")" && gdalbuildvrt -te "$te_min_x" "$te_min_y" "$te_max_x" "$te_max_y" -tr "$tr_x" "$tr_y" -input_file_list "$tmp_list" "$(basename "$tmp_vrt")")

gdalinfo "$tmp_vrt" >/dev/null
mv "$tmp_vrt" "$output_vrt"
echo "VRT built successfully."

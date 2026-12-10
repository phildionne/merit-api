#!/usr/bin/env bash
set -euo pipefail

base_dir="$(cd "$(dirname "$0")/.." && pwd)"

src_dir="$base_dir/data/canada/elv/clipped"
out_dir="$base_dir/data/canada/elv/cog"
source "$base_dir/scripts/tile_cache.sh"

mkdir -p "$out_dir"

shopt -s nullglob nocaseglob
inputs=("$src_dir"/*.tif "$src_dir"/*.tiff)

if [ "${#inputs[@]}" -eq 0 ]; then
  if [ -f "$src_dir/.empty-selection" ]; then
    prune_tiles "$out_dir"
    echo "No COGs to generate: the clip selection is empty."
    exit 0
  fi
  echo "No clipped GeoTIFFs found in $src_dir" >&2
  exit 1
fi

process_one() (
  in_tif="$1"
  base_name="$(basename "$in_tif")"
  out_tif="$out_dir/$base_name"
  signature="$(source_signature -- "$in_tif")"

  if cached_output "$out_tif" "$signature"; then
    echo "Skipping unchanged COG: $out_tif"
    return 0
  fi
  work_dir="$(mktemp -d "$out_dir/.cog.XXXXXX")"
  trap 'rm -rf "$work_dir"' EXIT

  echo "COGify $in_tif -> $out_tif"
  gdal_translate \
    -of COG \
    -co COMPRESS=ZSTD \
    -co LEVEL=9 \
    -co PREDICTOR=3 \
    -co BLOCKSIZE=512 \
    -co BIGTIFF=IF_SAFER \
    -co OVERVIEWS=NONE \
    "$in_tif" "$work_dir/$base_name"
  publish_tile "$work_dir/$base_name" "$out_tif" "$signature"
)

for in_tif in "${inputs[@]}"; do
  process_one "$in_tif"
done

prune_tiles "$out_dir" "${inputs[@]}"

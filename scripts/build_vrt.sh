#!/usr/bin/env bash
set -euo pipefail

base_dir="$(cd "$(dirname "$0")/.." && pwd)"

cog_dir="$base_dir/data/canada/elv/cog"
output_vrt="$base_dir/data/mosaic/canada_elv.vrt"
force="${FORCE:-0}"

export LC_ALL=C
cogs=()
for path in "$cog_dir"/*.tif*; do
  case "$path" in
    *.tif|*.tiff) cogs+=("$path") ;;
  esac
done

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

echo "Building VRT: $output_vrt"
python3 "$base_dir/scripts/mosaic_grid.py" "$output_vrt" "${cogs[@]}"
echo "VRT built successfully."

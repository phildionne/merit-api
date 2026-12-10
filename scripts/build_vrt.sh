#!/usr/bin/env bash
set -euo pipefail

base_dir="$(cd "$(dirname "$0")/.." && pwd)"

cog_dir="$base_dir/data/canada/elv/cog"
output_vrt="$base_dir/data/mosaic/canada_elv.vrt"
force="${FORCE:-0}"
source "$base_dir/scripts/tile_cache.sh"

export LC_ALL=C
shopt -s nullglob nocaseglob
cogs=()
for path in "$cog_dir"/*.tif*; do
  case "$path" in
    *.[tT][iI][fF]|*.[tT][iI][fF][fF]) cogs+=("$path") ;;
  esac
done

if [ "${#cogs[@]}" -eq 0 ]; then
  if [ -d "$cog_dir" ] && [ -r "$cog_dir" ] && [ -x "$cog_dir" ]; then
    remove_tile "$output_vrt"
  fi
  echo "No COGs found in $cog_dir" >&2
  exit 1
fi

mkdir -p "$(dirname "$output_vrt")"

signature="$(source_signature -- "${cogs[@]}")"
if [ "$force" != "1" ] && cached_output "$output_vrt" "$signature"; then
  echo "Up to date: $output_vrt"
  exit 0
fi

echo "Building VRT: $output_vrt"
python3 "$base_dir/scripts/mosaic_grid.py" "$output_vrt" "${cogs[@]}"
printf '%s\n' "$signature" > "$output_vrt.source"
echo "VRT built successfully."

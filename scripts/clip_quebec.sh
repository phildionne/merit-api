#!/usr/bin/env bash
set -euo pipefail

base_dir="$(cd "$(dirname "$0")/.." && pwd)"

src_dir="$base_dir/data/raw/tifs"
out_dir="$base_dir/data/canada/elv/clipped"
window_script="$base_dir/scripts/raster_window.py"
cache_script="$base_dir/scripts/tile_cache.sh"
source "$cache_script"

bbox_min_lon="${BBOX_MIN_LON:--82}"
bbox_min_lat="${BBOX_MIN_LAT:-43}"
bbox_max_lon="${BBOX_MAX_LON:--51}"
bbox_max_lat="${BBOX_MAX_LAT:-63}"
bbox_signature="$(source_signature "$bbox_min_lon" "$bbox_min_lat" "$bbox_max_lon" "$bbox_max_lat" --)"

parallel="${PARALLEL:-4}"

cpu_count="$(getconf _NPROCESSORS_ONLN 2>/dev/null || sysctl -n hw.ncpu 2>/dev/null || echo 1)"
warp_threads="ALL_CPUS"
if [ "$parallel" -gt 1 ]; then
  warp_threads=$((cpu_count / parallel))
  if [ "$warp_threads" -lt 1 ]; then
    warp_threads=1
  fi
fi

mkdir -p "$out_dir"
rm -f "$out_dir/.empty-selection"

inputs=()
input_list="$(mktemp)"
trap 'rm -f "$input_list"' EXIT
find -L "$src_dir" -type f \( -iname "*.tif" -o -iname "*.tiff" \) -print0 > "$input_list"
while IFS= read -r -d '' f; do
  base_name="$(basename "$f")"
  if matches_elv "$base_name"; then
    inputs+=("$f")
  fi
done < "$input_list"
rm -f "$input_list"
trap - EXIT

count_inputs="${#inputs[@]}"
if [ "$count_inputs" -eq 0 ]; then
  if [ -f "$src_dir/.empty-selection" ] &&
    [ "$(cat "$src_dir/.empty-selection")" = "$bbox_signature" ]; then
    prune_tiles "$out_dir"
    touch "$out_dir/.empty-selection"
    echo "No clips to generate: the discovery selection is empty."
    exit 0
  fi
  echo "No input GeoTIFFs found in $src_dir matching ELV naming" >&2
  exit 1
fi

process_one() {
  source "$cache_script"
  in_tif="$1"
  base_name="$(basename "$in_tif")"
  out_tif="$out_dir/$base_name"

  bbox=("$bbox_min_lon" "$bbox_min_lat" "$bbox_max_lon" "$bbox_max_lat")
  signature="$(source_signature "${bbox[@]}" -- "$in_tif")"
  if cached_output "$out_tif" "$signature"; then
    echo "Skipping unchanged output: $out_tif"
    return 0
  fi
  work_dir="$(mktemp -d "$out_dir/.clip.XXXXXX")"
  trap 'rm -rf "$work_dir"' EXIT
  info="$(gdalinfo "$in_tif")"
  nodata_val="$(awk -F'=' '/NoData Value=/{print $2; exit}' <<<"$info")"
  nodata_val="${nodata_val:--9999}"
  identity="$(gdalinfo -json "$in_tif" | python3 "$window_script" identity)"
  region="$work_dir/region.vrt"
  clip_source="$region"
  warp_args=(-te "${bbox[@]}" -t_srs EPSG:4326 -r near -dstnodata "$nodata_val"
    -multi -wo "NUM_THREADS=$warp_threads")

  if [ "$identity" = yes ]; then
    # The old text match selects a different grid than gdalwarp on subpixel-aligned tiles.
    if [[ "$info" == *'EPSG","4326'* || "$info" == *'EPSG,4326'* || "$info" == *'EPSG:4326'* ]]; then
      gdal_translate -q -of VRT -a_nodata "$nodata_val" \
        -projwin "$bbox_min_lon" "$bbox_max_lat" "$bbox_max_lon" "$bbox_min_lat" \
        "$in_tif" "$region"
    else
      gdalwarp -q -of VRT "${warp_args[@]}" "$in_tif" "$region"
      clip_source="$work_dir/warp.tif"
    fi
    gdal_translate -q -of VRT "$in_tif" "$work_dir/source.vrt"
    window="$(python3 "$window_script" overlap "$region" "$work_dir/source.vrt" "${bbox[@]}")"
    if [ -n "$window" ] && [ "$clip_source" != "$region" ]; then
      # A windowed warped VRT can break nearest-pixel ties differently than the original GTiff.
      gdalwarp -q -co SPARSE_OK=YES "${warp_args[@]}" "$in_tif" "$clip_source"
    fi
  else
    # Nonlinear warp approximations depend on GDAL's chunk layout. Keep the original warp
    # dimensions and default GTiff block shape; unallocated nodata blocks take no disk space.
    clip_source="$work_dir/warp.tif"
    gdalwarp -q -co SPARSE_OK=YES "${warp_args[@]}" "$in_tif" "$clip_source"
    gdal_translate -q -of VRT "$clip_source" "$region"
    window="$(gdal_footprint -q -t_cs pixel -convex_hull -max_points unlimited \
      -of GeoJSON -lco WRITE_BBOX=YES "$clip_source" /vsistdout/ | python3 "$window_script" valid-window "$region")"
  fi

  if [ -z "$window" ]; then
    remove_tile "$out_tif"
    echo "Skipping tile with no overlap: $in_tif"
    return 0
  fi
  read -r xoff yoff xsize ysize _ <<<"$window"
  full_grid="$(python3 "$window_script" full-grid "$region")"
  result="$work_dir/clip.tif"
  gdal_translate -q -srcwin "$xoff" "$yoff" "$xsize" "$ysize" \
    -mo "MERIT_FULL_GRID=$full_grid" "$clip_source" "$result"
  stats="$(gdalinfo -stats "$result")"
  if [[ "$stats" =~ STATISTICS_VALID_PERCENT=0([[:space:]]|$) ]]; then
    remove_tile "$out_tif"
    echo "Skipping empty clip: $in_tif"
    return 0
  fi
  publish_tile "$result" "$out_tif" "$signature"
  echo "Clipped $in_tif -> $out_tif"
}

export -f process_one
export window_script cache_script out_dir bbox_min_lon bbox_min_lat bbox_max_lon bbox_max_lat warp_threads

printf '%s\0' "${inputs[@]}" | \
  xargs -0 -n 1 -P "$parallel" bash -euo pipefail -c 'process_one "$1"' _

prune_tiles "$out_dir" "${inputs[@]}"

shopt -s nullglob nocaseglob
outputs=("$out_dir"/*.tif "$out_dir"/*.tiff)
if [ "${#outputs[@]}" -eq 0 ]; then
  touch "$out_dir/.empty-selection"
fi

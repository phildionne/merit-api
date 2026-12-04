#!/usr/bin/env bash
set -euo pipefail

base_dir="$(cd "$(dirname "$0")/.." && pwd)"

src_dir="$base_dir/data/raw/tifs"
out_dir="$base_dir/data/canada/elv/clipped"
window_script="$base_dir/scripts/raster_window.py"

bbox_min_lon="${BBOX_MIN_LON:--82}"
bbox_min_lat="${BBOX_MIN_LAT:-43}"
bbox_max_lon="${BBOX_MAX_LON:--51}"
bbox_max_lat="${BBOX_MAX_LAT:-63}"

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

matches_elv() {
  local base_name lower
  base_name="$1"
  lower="$(printf '%s' "$base_name" | tr '[:upper:]' '[:lower:]')"
  [[ "$lower" == *_elv.tif || "$lower" == *_elv.tiff || "$lower" == *-elv.tif || "$lower" == *-elv.tiff ]]
}

inputs=()
while IFS= read -r -d '' f; do
  base_name="$(basename "$f")"
  if matches_elv "$base_name"; then
    inputs+=("$f")
  fi
done < <(find -L "$src_dir" -type f \( -iname "*.tif" -o -iname "*.tiff" \) -print0)

count_inputs="${#inputs[@]}"
if [ "$count_inputs" -eq 0 ]; then
  echo "No input GeoTIFFs found in $src_dir matching ELV naming" >&2
  exit 1
fi

process_one() {
  in_tif="$1"
  base_name="$(basename "$in_tif")"
  out_tif="$out_dir/$base_name"

  if [ -f "$out_tif" ]; then
    echo "Skipping existing output: $out_tif"
    return 0
  fi

  info="$(gdalinfo "$in_tif")"

  nodata_val="$(printf '%s\n' "$info" | awk -F'=' '/NoData Value=/{print $2; exit}')"
  if [ -z "$nodata_val" ]; then
    nodata_val="-9999"
  fi

  # Fast filename-based skip: MERIT tiles use n/s + lat, e/w + lon in degrees.
  if [[ "$base_name" =~ ^([ns])([0-9]+)([ew])([0-9]+)_ ]]; then
    lat_sign="${BASH_REMATCH[1]}"
    lat_deg="${BASH_REMATCH[2]}"
    lon_sign="${BASH_REMATCH[3]}"
    lon_deg="${BASH_REMATCH[4]}"

    lat0=$((10#${lat_deg}))
    lon0=$((10#${lon_deg}))

    if [ "$lat_sign" = "s" ]; then
      lat0=$(( -lat0 ))
    fi
    if [ "$lon_sign" = "w" ]; then
      lon0=$(( -lon0 ))
    fi

    # Tiles are 5x5 degrees for MERIT. Compute tile bounds.
    lat_min="$lat0"
    lat_max=$((lat0 + 5))
    lon_min="$lon0"
    lon_max=$((lon0 + 5))

    if ! awk -v minx="$bbox_min_lon" -v miny="$bbox_min_lat" -v maxx="$bbox_max_lon" -v maxy="$bbox_max_lat" \
      -v tminx="$lon_min" -v tminy="$lat_min" -v tmaxx="$lon_max" -v tmaxy="$lat_max" \
      'BEGIN{ if (maxx < tminx || minx > tmaxx || maxy < tminy || miny > tmaxy) exit 1; else exit 0 }'; then
      echo "Skipping tile outside bbox (filename-based): $in_tif"
      return 0
    fi
  fi

  # Clip only the overlap between the source and the region, on the grid the full-region clip
  # produces (anchored on the region, not on the source), so pixel values do not change.
  # build_vrt.sh restores the full region as the mosaic extent. The VRTs read no pixels.
  work_dir="$(mktemp -d)"
  if printf '%s\n' "$info" | grep -q 'EPSG","4326' || printf '%s\n' "$info" | grep -q 'EPSG,4326' || printf '%s\n' "$info" | grep -q 'EPSG:4326'; then
    gdal_translate -q -of VRT \
      -projwin "$bbox_min_lon" "$bbox_max_lat" "$bbox_max_lon" "$bbox_min_lat" \
      -a_nodata "$nodata_val" \
      "$in_tif" "$work_dir/region.vrt"
    window="$(python3 "$window_script" overlap "$work_dir/region.vrt" "$in_tif")"
    if [ -n "$window" ]; then
      read -r xoff yoff xsize ysize _ <<<"$window"
      echo "Clipping (EPSG:4326 fast path) $in_tif -> $out_tif"
      gdal_translate -srcwin "$xoff" "$yoff" "$xsize" "$ysize" "$work_dir/region.vrt" "$out_tif"
    fi
  else
    # Intersect in the target CRS: the source's warped footprint against the region grid.
    gdalwarp -q -of VRT \
      -te "$bbox_min_lon" "$bbox_min_lat" "$bbox_max_lon" "$bbox_max_lat" \
      -t_srs EPSG:4326 \
      "$in_tif" "$work_dir/region.vrt"
    gdalwarp -q -of VRT -t_srs EPSG:4326 "$in_tif" "$work_dir/footprint.vrt"
    window="$(python3 "$window_script" overlap "$work_dir/region.vrt" "$work_dir/footprint.vrt")"
    if [ -n "$window" ]; then
      read -r _ _ _ _ te_min_x te_min_y te_max_x te_max_y res_x res_y <<<"$window"
      echo "Clipping (reproject) $in_tif -> $out_tif"
      gdalwarp \
        -te "$te_min_x" "$te_min_y" "$te_max_x" "$te_max_y" \
        -tr "$res_x" "$res_y" \
        -t_srs EPSG:4326 \
        -r near \
        -dstnodata "$nodata_val" \
        -multi -wo NUM_THREADS="$warp_threads" \
        "$in_tif" "$out_tif"
    fi
  fi
  rm -rf "$work_dir"

  if [ -z "$window" ]; then
    echo "Skipping non-intersecting tile: $in_tif"
    return 0
  fi
  remove_if_empty "$out_tif"
  return 0
}

remove_if_empty() {
  local out_tif="$1"
  valid_percent="$(gdalinfo -stats "$out_tif" | awk -F'=' '/STATISTICS_VALID_PERCENT/{print $2; exit}')"
  if [ -n "$valid_percent" ]; then
    if awk -v vp="$valid_percent" 'BEGIN{ if ((vp + 0) == 0) exit 0; else exit 1 }'; then
      echo "Clipped raster is empty (all nodata). Removing $out_tif"
      rm -f "$out_tif"
      rm -f "$out_tif.aux.xml"
      return 0
    fi
  fi

  return 0
}

export -f process_one remove_if_empty
export window_script out_dir bbox_min_lon bbox_min_lat bbox_max_lon bbox_max_lat warp_threads

printf '%s\0' "${inputs[@]}" | \
  xargs -0 -n 1 -P "$parallel" -I {} bash -c 'process_one "$@"' _ {}

matches_elv() {
  local lower
  lower="$(printf '%s' "$1" | tr '[:upper:]' '[:lower:]')"
  [[ "$lower" == *_elv.tif || "$lower" == *_elv.tiff || "$lower" == *-elv.tif || "$lower" == *-elv.tiff ]]
}

source_signature() {
  python3 - "$@" <<'PYTHON'
import hashlib
import json
import math
import pathlib
import sys

bbox, sources = sys.argv[1:sys.argv.index("--")], sys.argv[sys.argv.index("--") + 1:]
if bbox:
    west, south, east, north = map(float, bbox)
    if not all(map(math.isfinite, (west, south, east, north))) or west >= east or south >= north:
        raise ValueError("Invalid clip bbox")
entries = []
for source in sources:
    path = pathlib.Path(source).absolute()
    target = path.resolve(strict=True)
    info = target.stat()
    entries.append((
        str(path), str(target), info.st_dev, info.st_ino,
        info.st_size, info.st_mtime_ns, info.st_ctime_ns,
    ))
print(hashlib.sha256(json.dumps([bbox, entries]).encode()).hexdigest())
PYTHON
}

cached_output() {
  local output="$1" signature="$2"
  [ -f "$output" ] && [ -f "$output.source" ] && [ "$(cat "$output.source")" = "$signature" ]
}

remove_tile() {
  rm -f "$1" "$1.source" "$1.aux.xml"
}

publish_tile() {
  local result="$1" output="$2" signature="$3"
  printf '%s\n' "$signature" > "$result.source"
  rm -f "$output.source" "$output.aux.xml"
  mv -f "$result" "$output"
  mv -f "$result.source" "$output.source"
}

prune_tiles() (
  local out_dir="$1" output input selected
  shift
  shopt -s nullglob nocaseglob
  for output in "$out_dir"/*.tif "$out_dir"/*.tiff; do
    selected=0
    for input in "$@"; do
      if [ "${input##*/}" = "${output##*/}" ]; then
        selected=1
        break
      fi
    done
    if [ "$selected" -eq 0 ]; then
      echo "Removing deselected tile: $output"
      remove_tile "$output"
    fi
  done
)

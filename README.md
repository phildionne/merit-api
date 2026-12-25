# MERIT-API

River elevation API backed by [NRCan CanElevation MRDEM-30 DTM](https://datacube.services.geo.ca/pgstac/api/collections/mrdem-30) (OGL-Canada), using the native 30 m Canada Atlas Lambert grid (EPSG:3979) and elevations in metres relative to CGVD2013. The service name and existing HTTP response fields remain unchanged; `source.provider` identifies the actual data source.

The API queries a local Québec-area Cloud Optimized GeoTIFF (COG), taking the minimum valid elevation among the containing cell and its eight neighbors. There are no request-time calls to NRCan.

## Quickstart: Data

Install GDAL (`gdal_translate`) and the pinned Python dependencies:

```bash
brew install gdal
mise exec -- make sync
mise exec -- uv run python scripts/prepare_mrdem.py --output data/mrdem/quebec-dtm.tif
```

The preparation script accesses the national DTM COG via GDAL HTTP range reads, clips the projected bounding rectangle of the Québec-area bbox (longitude -82 to -51, latitude 43 to 63), and adds a one-cell halo for neighborhood sampling. It does not reproject, resample, or change the vertical datum. The output is a native-grid Float32 BigTIFF COG with no overviews, encoded with `LERC_ZSTD` and `MAX_Z_ERROR=0.0499` m (a conservative ≤0.05 m compression-error bound). Valid masks and nodata are preserved. The compression bound is recorded in the COG metadata, prep manifest and API response. Allow space for the compressed output and, if replacing an existing clip, the old file as well.

Use `--bbox WEST SOUTH EAST NORTH` to change coverage. A source-identity (ETag, length, last-modified), bounds, and creation-options manifest invalidates stale clips. Valid unchanged clips are reused; failures retain the old clip. Restart the API after replacing a clip so it opens the new local file. `--source` also supports a local raster for testing.

## Legacy MERIT data preparation (overlay workflow and rollback only)

The following manual MERIT workflow remains for the existing Terracotta overlay tooling; the elevation API no longer reads its products.

### 1. Install GDAL locally

You need GDAL 3.8 or newer (`gdalinfo`, `gdalwarp`, `gdal_translate`, `gdal_footprint`, `gdaldem`, `gdalbuildvrt`), `python3`, `curl`, `unzip`, and `tar` available in your `PATH`.

```bash
brew install gdal
```

### 2. Prepare directories

- Validates required tools and prints versions.
- Creates the full data directory layout under `data/`

```bash
./scripts/check_deps.sh
./scripts/prepare_dirs.sh
```

Canonical local elevation layout after bootstrap:

- `data/canada/elv/clipped/`
- `data/canada/elv/cog/`
- `data/mosaic/canada_elv.vrt`

### 3. Manual download step

**Important:** MERIT-Hydro downloads require a license/registration. This project **does not** bypass that gate.

- Register/accept MERIT-Hydro license and obtain download credentials
- Download MERIT archives into `data/raw/downloads/`.
- By default, the processing scripts use a Quebec-focused bbox (`lon -82..-51`, `lat 43..63`):
  - N60–N90: `elv_n60w090.tar`, `elv_n60w060.tar`
  - N30–N60: `elv_n30w090.tar`, `elv_n30w060.tar`

### 4. Unpack and discover

- Unpacks archives into shared `data/raw/extracted/`.
- Finds `.tif`/`.tiff` and symlinks them into shared `data/raw/tifs/`.
- For performance, applies a filename-based bbox prefilter so obvious non-intersecting tiles are not linked for downstream steps.

```bash
./scripts/unpack_and_discover.sh
```

### 5. Clip to bbox

- Clips each input raster to its overlap with the configured bbox, on the pixel grid a full-bbox clip would use, and skips rasters that do not overlap
- Keeps one pixel of padding at internal clip edges for mosaic resampling. Reprojected inputs use a sparse temporary warp on the original target grid before cropping: changing GDAL’s warp dimensions can change nearest-neighbor values.
- Deletes fully nodata outputs (empty clips)
- Reuses a clip only when its source identity and bbox match; removes clips for deselected inputs
- `scripts/build_vrt.sh` sets the mosaic extent to the grid of the original full-bbox clips, so trimming tiles does not shrink coverage

```bash
./scripts/clip_quebec.sh
```

### 6. COGify the clipped tiles

- Converts each clipped raster into a Cloud-Optimized GeoTIFF (COG)
- Reuses a COG only when its clipped input is unchanged; removes COGs for deselected clips
- COGs use moderate lossless compression (`COMPRESS=ZSTD`, `LEVEL=9`, `PREDICTOR=3`) and disable overviews (`OVERVIEWS=NONE`) to reduce storage usage

```bash
./scripts/cogify.sh
```

### 7. Build VRT mosaics

Builds variable-specific mosaics from COGs using `gdalbuildvrt`:

```bash
./scripts/build_vrt.sh
```

The script is incremental: it rebuilds when the COG inventory or source file identity changes, including removed tiles. Use `FORCE=1` to rebuild unconditionally.

Run discovery and these stages in order after changing the bbox or input files. If discovery finds elevation sources but selects none, or clipping succeeds but selects no pixels, COGify removes the old COGs and VRT generation removes the old mosaic and reports that no COGs are available. Failed clip or COG conversions retain the previous tile. After cleaning intermediate data, restore the inputs before rerunning these stages.

## Quickstart: API

Serve both the API and a Terracotta tile server:

```bash
docker compose up --build
```

Make a request:

```bash
curl -H "X-API-Key: dev-local-key" \
  -H "Content-Type: application/json" \
  -X POST "http://localhost:8000/elevations" \
  -d '{
    "points": [
      {
        "id": "point-0",
        "coordinates": [-71.2080, 46.8139]
      },
      {
        "id": "point-1",
        "coordinates": [-71.2050, 46.8145]
      }
    ]
  }'
```

Example response shape:

```json
{
  "version": 1,
  "source": {
    "provider": "mrdem",
    "max_compression_error_m": 0.05,
    "generated_at": "2026-03-17T12:00:00.000Z",
    "request_id": "req-123"
  },
  "data": {
    "points": [
      {
        "id": "point-0",
        "elevation_m": 400.0,
        "status": "ok"
      },
      {
        "id": "point-1",
        "elevation_m": null,
        "status": "nodata"
      }
    ]
  },
  "quality": {
    "total": 2,
    "ok": 1,
    "nodata": 1,
    "out_of_coverage": 0,
    "coverage_ratio": 0.5
  }
}
```

API Endpoints:

- **GET `/health`** is liveness-only and always returns HTTP 200 with `{ "ok": true, "status": "alive" }`. Docker `HEALTHCHECK` probes this endpoint.
- **GET `/ready`** is readiness and returns:
  - HTTP 200 with `{ "ok": true, "status": "ready", "checks": { "api_key": true, "dem": true } }` when the service is ready.
  - HTTP 503 with `{ "ok": false, "status": "not_ready", "checks": ... }` when API key or DEM prerequisites are missing. At initialization, the DEM check validates the local single-band 30 m EPSG:3979 COG and reads a 1×1 band-1 window; it does not verify every block or reopen the file on subsequent successful readiness checks.
- **POST `/elevations`**:
  - Accepts a JSON body containing `points`.
  - Each point must include a unique string `id` plus GeoJSON-style `coordinates` in `[lng, lat]` order.
  - Rejects request bodies larger than `MAX_REQUEST_BODY_BYTES` (default `2000000`) with HTTP 413 and `error.code="payload_too_large"`.
  - Returns the original `id` alongside `elevation_m` and `status`; coordinates are transformed from WGS84 into the native grid. The minimum finite, non-nodata value of the containing cell and its eight neighbors is sampled once per unique pixel. Neighborhoods are clipped at raster edges; a neighborhood with no valid cells returns `nodata`.
  - Preserves point order in the response.
  - Reports `source.provider: "mrdem"` and `source.max_compression_error_m: 0.05` so clients can track the source and bounded compression error without deployment-specific configuration. The compression bound is not a claim about absolute DEM or water-surface accuracy.
  - Aggregates `quality` from the returned point statuses.
  - Out-of-coverage points return `status: "out_of_coverage"` and `elevation_m: null` in the payload (HTTP 200).

Error envelope:

```json
{
  "error": {
    "code": "invalid_request",
    "message": "Invalid request payload"
  },
  "request_id": "req_123"
}
```


### Authentication

All data endpoints require an API key via the `X-API-Key` header.

## Production deployment (Railway)

Railway builds the API from `Dockerfile.api`, mounts the persistent DEM volume at `/data`, and exposes the public domain for the FastAPI service.

Railway service configuration is versioned in [`railway.json`](railway.json).

### 1. Install, login, and link the repo

Install the Railway CLI if needed:

```bash
brew install railway
```

Authenticate and confirm the active workspace:

```bash
railway login
railway whoami --json
```

Link this repo to the target Railway project/environment/service:

```bash
railway link
railway status --json
```

### 2. Configure the service

At minimum, set the shared API key:

```bash
railway variable set API_KEY="your-secret-key" --service merit-api
```

If you are creating the service from scratch, `railway.json` already declares the core service shape. In Railway, make sure the service also has:

- builder: `DOCKERFILE`
- dockerfile path: `/Dockerfile.api`
- volume mounted at `/data`
- health check path: `/health`

Verify the current config:

```bash
railway environment config --json
```

### 3. Deploy once to create the service and volume

Deploy the current repo:

```bash
railway up --detach -m "Initial merit-api deploy"
```

Then confirm the service is up:

```bash
railway service status --service merit-api --json
railway logs --service merit-api --lines 100 --json
```

The API emits structured JSON logs to `stdout`/`stderr` so Railway can index custom fields. The canonical fields are `level`, `message`, `request_id`, `event`, `path`, `status_code`, and `duration_ms`, which makes filters like `@level:error`, `@event:request_completed`, and `@request_id:<id>` usable in Railway Observability.

### 4. Prepare MRDEM directly on the Railway volume

For a fresh service, deploy the image, then run the included preparation script inside the service. For an existing MERIT service, schedule a maintenance window: the MRDEM reader cannot serve legacy MERIT files, and `/ready` will return 503 during clip preparation. Before cutover, verify a complete independent copy of the legacy VRT and referenced COGs and check free space on the volume. Do not delete the existing dataset unless downtime and removal have been authorized. The national COG is approximately 78 GiB; the projected Québec clip is approximately 80,743 × 93,734 cells (28.2 GiB uncompressed). A stratified 150-native-tile sample estimated LERC_ZSTD output at 3.77 GB (approximate 95% interval 3.37–4.17 GB); actual size is checked before publication. Keeping the prior bbox avoids losing river corridors outside Québec's administrative polygon.

```bash
railway ssh --service merit-api 'python /app/scripts/prepare_mrdem.py'
```

Without SSH, use the opt-in startup preparation action. It is unset by default, so normal deployments do not prepare data or delete anything.

1. Set `MRDEM_PREP_ACTION=inventory` on the target merit-api service and redeploy. The startup script logs free/total volume bytes, root entries, each legacy serving file's relative path, size and SHA-256, and the overall `MRDEM_LEGACY_DIGEST`.
2. Compare **every** logged legacy file with an independent rollback copy. Only if all match and legacy removal is authorized, set `MRDEM_PREP_ACTION=prepare` and `MRDEM_LEGACY_DIGEST` to the verified digest. The startup script rechecks the remote source reachability, exact legacy inventory and free space, then deletes only matching `canada/elv/cog/*.tif[f]` and `mosaic/canada_elv.vrt` files. A fresh volume with no legacy serving files needs no digest. Alternatively, set `MRDEM_PREP_ACTION=prepare-retain` to leave every legacy file untouched and cap preparation at the smaller of 4.3 GB and actual free space minus 100 MB. Use this when verification fails or when retaining a rollback on the volume is preferable.
3. Monitor deployment logs and `/ready`. The action limits the isolated COG writer to 4,300,000,000 bytes and aborts without publishing if the limit or free-space preflight fails. Interrupted partial files are cleaned before retry. The API runs normally in parallel and `/health` remains live; no input is served until `/ready` is good.
4. Remove both temporary variables after successful preparation and verify `/ready` after redeploy.

To reclaim legacy space **after** a successful `prepare-retain` deployment, use `MRDEM_PREP_ACTION=purge-legacy` with `MRDEM_LEGACY_DIGEST` set to the explicitly approved inventory digest. Obtain removal authorization first (including acceptance of losing the existing rollback if no independent copy matches), and ensure no other volume writers (including SFTP or legacy scripts) run during the purge. With the preparation lock held, this action validates the published local MRDEM raster and manifest against the Railway preparation settings, requires an exact inventory match before removing any remaining legacy files, and logs volume usage before and after plus the final empty legacy inventory. It does not download or rebuild MRDEM. Confirm the removal log, empty inventory, `/ready`, and elevation spot checks; then remove both temporary variables and redeploy normally.

This writes `/data/mrdem/quebec-dtm.tif` and its manifest on the existing `merit-api-storage` volume. The national COG is not downloaded to the Mac or transferred as an archive. To roll back, redeploy the previous MERIT-serving revision and restore its verified VRT/COG layout on `/data` from the independent copy if the original files were removed; verify `/ready` before resuming requests.

#### Add regional coverage without rebuilding the primary clip

The primary raster owns its entire footprint, including overlap, nodata and clipped edge samples. Points outside it try `MRDEM_SUPPLEMENT_PATHS` in order; the first raster containing a point owns it, even when the result is nodata. `/ready` validates every configured raster. The response schema and source metadata do not change.

`MRDEM_PREP_REGION` takes a bundled manifest name (only `ontario` ships) or an absolute path to a JSON manifest on the service, such as `/data/regions/example.json`. Committing a `<name>.json` manifest to `scripts/regions/` packages it in the Railway image for selection by name, without an SSH key. A manifest has exactly these fields:

```json
{"region": "example", "bbox": [-120, 49, -110, 54]}
```

`region` is a lowercase alphanumeric identifier with optional separating hyphens, used for `/data/mrdem/<region>-dtm.tif`; `quebec` is reserved for the primary. `bbox` is `[west, south, east, north]` in WGS84. Derive bounds from the intended boundary or service area before building. Preparation writes the projected axis-aligned rectangle plus one pixel of padding, clipped to the available NRCan grid. It does not mask administrative borders, reproject, or support a bbox crossing the antimeridian. For widely separated areas use multiple clips; an oversized rectangle wastes storage. All files use the same native north-up EPSG:3979 30 m grid, so a different grid or gaps in the national source are not covered by adding a manifest.

**Ontario example:** The bundled manifest uses StatsCan bounds `[-95.15601, 41.67696, -74.32038, 56.86171]`.

1. Obtain approval for the build and any volume expansion. An estimate from 288 compressed blocks is **2.34 GB** for the Ontario file (approximate sampling interval **2.25–2.43 GB**, not a full build). With a 3 GB cap, check that the mounted filesystem has at least **3.1 GB free** after retaining the primary and any existing Ontario file. Use the read-only `inventory` startup action if needed. Keep one API worker, and avoid concurrent volume writers.
2. Capture authenticated `/elevations` results for existing Québec/Labrador rivers and an overlap point, and verify `/ready`. Leave the Ontario file out of `MRDEM_SUPPLEMENT_PATHS`. Deploy with `MRDEM_PREP_ACTION=prepare-region`, `MRDEM_PREP_REGION=ontario`, and `MRDEM_PREP_MAX_OUTPUT_BYTES=3000000000`. The startup action writes `/data/mrdem/ontario-dtm.tif` and its build metadata under a separate lock; it neither rebuilds the primary nor touches legacy files. Configured coverage remains available during preparation. Wait for `Prepared … ontario-dtm.tif` (or `MRDEM clip is current`) in the logs; a successful service deployment alone does not prove the background build succeeded.
3. Remove all three temporary build variables and append `/data/mrdem/ontario-dtm.tif` to `MRDEM_SUPPLEMENT_PATHS`, then redeploy. Verify `/ready` and compare the earlier `data.points` with the new responses for exact parity. Test the upper English River (`lng=-92.25179303`, `lat=49.99494230`): the primary alone returns `out_of_coverage`; with Ontario enabled, expect `ok` and approximately **371.99 m**. Test an overlap station such as the Petawawa River mainstem (`lng=-77.32326462`, `lat=45.88372996`) for an unchanged value.
4. To undo, remove only the Ontario entry from `MRDEM_SUPPLEMENT_PATHS` (unset it if the list is empty) and clear any remaining build variables. Redeploy and verify the primary baseline and `/ready`. The Ontario file becomes unused and can remain in place; no file deletion is needed.

### 5. Verify the deployment end to end

Check service state and recent logs, `/ready`, and authenticated `/elevations` at known points. Keep one API worker and the GDAL cache bounded to 128 MiB.

### Configuration

Primary environment variables:

- `API_KEY`: shared secret for `X-API-Key`; required for successful `/elevations` requests and for `/ready` to return HTTP 200
- `MRDEM_PATH` (default `/data/mrdem/quebec-dtm.tif`): path to the local MRDEM COG. The old `DEM_PATH` setting is ignored.

Optional:

- `MRDEM_SUPPLEMENT_PATHS` (unset by default): ordered local MRDEM COG paths separated by the OS path separator (`:` on Railway). `/ready` checks each file is readable, uses the supported MRDEM CRS/format and aligns to the primary pixel grid.
- `ALLOWED_ORIGINS` (default `*`): comma-separated list of origins for CORS
- `MAX_REQUEST_BODY_BYTES` (default `2000000`): maximum HTTP request body size accepted by the API
- `PORT` (default `8000` in the container): bind port used by gunicorn and the container health check
- `WEB_CONCURRENCY` (default `1`): gunicorn worker count; keep at one for Railway
- `GDAL_CACHEMAX` (default `128` in Docker): block cache size in MiB
- `LOG_LEVEL` (default `info`)
- `MERIT_TRUST_X_REQUEST_ID` (default `true`): when enabled, echoes a caller-supplied `X-Request-ID`; otherwise generates a new request ID
- `MERIT_ENABLE_DOCS` (default `true`): enables FastAPI `/docs`, `/redoc`, and `/openapi.json`

Legacy archive import variables (overlay workflow and rollback only):

- `ARCHIVE_URL`: HTTPS URL for a single `.tar.gz` archive to import into Railway
- `ARCHIVE_PART_URLS`: space-separated HTTPS URLs for split archive parts; use this instead of `ARCHIVE_URL`
- `DEST` (default `/data`): extraction destination inside the Railway volume
- `ARCHIVE_PATH` (default `/tmp/data.tar.gz`): temporary archive path inside the Railway container

Legacy MERIT processing script overrides:

- `BBOX_MIN_LON`, `BBOX_MIN_LAT`, `BBOX_MAX_LON`, `BBOX_MAX_LAT`: override the default Quebec-focused clip bbox used by `scripts/unpack_and_discover.sh` and `scripts/clip_quebec.sh`
- `PARALLEL` (default `4`): number of parallel clip jobs used by `scripts/clip_quebec.sh`
- `FORCE=1`: forces re-extraction in `scripts/unpack_and_discover.sh` and unconditional VRT rebuilds in `scripts/build_vrt.sh`

Smoke test variables:

- `API_URL` (default `http://localhost:8000`): base URL checked by `scripts/smoke_test.sh`
- `SMOKE_API_KEY` or `API_KEY`: API key used by authenticated smoke checks


## Terracotta

Terracotta is configured in this repo for the overlay workflow (`/data/overlays/{tile}_{layer}_{band}.vrt`). It does **not** replace the FastAPI elevation API.

```bash
docker compose up --build terracotta
```

### List datasets

```bash
curl http://127.0.0.1:8080/datasets
```

Example response for the overlay registry:

```json
{ "datasets": [{ "tile": "mosaic", "layer": "elvhypsometric", "band": "r" }], "limit": 100, "page": 0 }
```

### Overlay tile URL template

The viewer uses:

```
http://127.0.0.1:8080/rgb/mosaic/elvhypsometric/{z}/{x}/{y}.png?r=r&g=g&b=b
```

Run these once before serving overlays:

```bash
./scripts/make_hypsometric_overlay.sh
./scripts/build_overlay_band_vrts.sh
```

## Viewer

The repo includes `viewer/index.html`, a simple static viewer with:

- A basemap for context
- The Terracotta elevation tile layer
- Dataset coverage outlines and aggregate bounds derived from Terracotta dataset tile keys
- A live elevation readout that calls FastAPI `POST /elevations` with `X-API-Key`
- An in-page config panel for API base URL, Terracotta base URL, and API key

### Run it

1. Start FastAPI and Terracotta: `docker compose up --build`
2. Serve the `viewer/` folder:

```bash
python3 -m http.server 63783 -d viewer
```

Open: `http://localhost:63783/`

The viewer supports three configuration sources (highest priority first):

1. Query params (`?apiBase=...&terracottaBase=...&apiKey=...`)
2. `localStorage` (saved by the in-page config panel)
3. `window.MERIT_CONFIG` template object (`API_BASE`, `TERRACOTTA_BASE`, `API_KEY`)

API keys are scoped to their API origin (scheme, host, and port). Changing the
origin without supplying a new key clears the previously selected key. Saved
keys from older viewer versions must be entered again; they have no origin
binding.

## Hypsometric overlay workflow

This repo can generate a pre-colored elevation overlay (0–1000m ramp) and serve it via Terracotta, with a Leaflet opacity slider in the viewer.

The viewer requests the overlay via the mosaic dataset:

```
http://127.0.0.1:8080/rgb/mosaic/elvhypsometric/{z}/{x}/{y}.png?r=r&g=g&b=b
```

### 1. Generate overlays (pre-colored COGs)

```bash
./scripts/make_hypsometric_overlay.sh
```

This writes files like:

- `data/overlays/n40w060_elvhypsometric.tif`

### 2. Build band VRTs for RGB serving

Terracotta's `/rgb` endpoint expects **three datasets** (r/g/b). We create lightweight VRTs that expose the overlay's R, G, B bands as separate datasets, both per-tile and as a mosaic dataset.

```bash
./scripts/build_overlay_band_vrts.sh
```

Outputs (examples):

- Per-tile: `data/overlays/n40w060_elvhypsometric_r.vrt`, `..._g.vrt`, `..._b.vrt`
- Mosaic: `data/overlays/mosaic_elvhypsometric_r.vrt`, `..._g.vrt`, `..._b.vrt`

### 3. Serve overlays with Terracotta

Terracotta is configured to serve the per-tile and mosaic band VRTs:

```bash
docker compose up --build terracotta
```

### Notes

- Terracotta key values **cannot contain underscores**, so the overlay layer key is `elvhypsometric` (not `elv_hypsometric`).
- If you change the overlay name or ramp, regenerate the overlays and rebuild the mosaic VRTs.

## Troubleshooting

### GDAL / PROJ issues

- If `gdalinfo` or `gdalwarp` fail with projection errors, ensure GDAL is installed with PROJ data and environment variables are set properly for your system.

### Legacy MERIT nodata / empty clips

If a clipped raster is fully nodata, it is deleted automatically. This can happen if your bbox does not intersect a tile.

### Legacy MERIT VRT references missing files

The VRT references the COG file paths at build time. If you move or delete COGs, or an overlay server runs in Docker with `/data` mounted, rebuild the VRT using:

```bash
./scripts/build_vrt.sh
```

## Legacy MERIT data size & storage

MERIT-Hydro tiles can be large. The workflow stores:

- Raw downloads
- Extracted data
- Clipped tiles
- COGs

After you validate your legacy VRTs, you can consider deleting intermediate clips to save space, keeping only:

- `data/canada/elv/cog/`
- `data/mosaic/canada_elv.vrt`

Use this helper to remove intermediate files in one step:

```bash
./scripts/cleanup_intermediate_data.sh
```

It removes:

- `data/raw/extracted/*`
- `data/raw/tifs/*`
- `data/canada/elv/clipped/*`

## Sampling performance

`POST /elevations` maps original WGS84 coordinates to native MRDEM pixels and deduplicates by pixel. Dense batches read the smallest rectangle covering each occupied 128×128 pixel bucket, including a one-cell halo, and scatter the 3×3 neighborhood minima back in input order. Smaller or sparser batches read a clipped 3×3 window per unique pixel. Both paths ignore nodata and nonfinite cells and return identical values, including raster-edge behavior.

To compare paths on a local clip:

```bash
mise exec -- uv run python scripts/benchmark_sampling.py data/mrdem/quebec-dtm.tif
```

Each worker opens the COG once, under a lock, with `rasterio.open(..., thread_safe=True)`, so concurrent requests in one worker can read it safely; the reader is closed at shutdown.

## Dependency maintenance

- `Dockerfile.terracotta` pins Terracotta to a specific version for reproducible builds.
- Recommended update cadence: review and bump pinned service/runtime dependencies monthly or during planned release windows.

## Tests

Contract tests cover readiness semantics, auth, batch response shape, out-of-bounds handling, and endpoint removal behavior.

```bash
make sync
make ci
```

For narrower local checks:

```bash
make fmt
make fmt-check
make lint
make typecheck
make test
```

The equivalent `uv` commands remain:

```bash
UV_CACHE_DIR=.uv-cache uv sync --locked --group dev
UV_CACHE_DIR=.uv-cache uv run ruff format --check src tests scripts
UV_CACHE_DIR=.uv-cache uv run ruff check .
UV_CACHE_DIR=.uv-cache uv run basedpyright --project basedpyrightconfig.json
UV_CACHE_DIR=.uv-cache uv run pytest -q tests
```

Ruff formatting, Ruff linting, and BasedPyright are enforced in CI. The current BasedPyright policy uses `failOnWarnings: true` on the active ruleset, while a narrower set of higher-noise diagnostic categories remains intentionally suppressed in `basedpyrightconfig.json` for future cleanup.

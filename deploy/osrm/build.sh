#!/usr/bin/env bash
# Prepare the street networks for the tour tool (OSRM): cargo bike with
# hills, and car, for Switzerland. Runs on your own computer with Docker,
# not on the server (the server has too little memory for this step).
#
#   REGION=zuerich ./deploy/osrm/build.sh       # download + prepare
#   ./deploy/osrm/build.sh --upload tour-tool   # then copy to the server
#
# REGION: only this part of Switzerland (smaller networks that fit into
# the memory of a small server; stops outside it are crow-fly):
#   zuerich   canton of Zurich with some margin (Zurich, Winterthur, ...)
#   lon0,lat0,lon1,lat1   any box
#   (empty)   all of Switzerland: needs a server with about 8 GB memory
#
# Needs Docker with about 8 GB memory (Docker Desktop: Settings > Resources)
# and about 10 GB free disk. Output: $OSRM_OUT (default ~/tour-tool-osrm).
#
# Map: OpenStreetMap via Geofabrik (new every day; once a month is plenty).
# Elevation: swisstopo swissALTIRegio (terrain model without buildings,
# 10 m), resampled to RES degrees; made once and kept (FORCE_DEM=1 to redo).
# Cargo bike model: CARGO_MASS_KG, CARGO_POWER_W, ... (see cargobike.lua).
set -euo pipefail
export LC_ALL=C

HERE="$(cd "$(dirname "$0")" && pwd)"
OUT="${OSRM_OUT:-$HOME/tour-tool-osrm}"
PBF_URL="${PBF_URL:-https://download.geofabrik.de/europe/switzerland-latest.osm.pbf}"
DEM_URL="${DEM_URL:-https://data.geo.admin.ch/ch.swisstopo.swissaltiregio/swissaltiregio/swissaltiregio_2056_5728.tif}"
BBOX="${BBOX:-5.90 45.78 10.53 47.84}"      # lon_min lat_min lon_max lat_max
RES="${RES:-0.0003}"                        # degrees, ~25 m
OSRM_IMAGE="${OSRM_IMAGE:-ghcr.io/project-osrm/osrm-backend:v6.0.0}"
REGION="${REGION:-}"
case "$REGION" in
  zuerich|zurich) REGION="8.30,47.13,9.05,47.72" ;;
esac
GDAL_IMAGE="${GDAL_IMAGE:-ghcr.io/osgeo/gdal:ubuntu-small-3.10.0}"
UPLOAD=""
if [[ "${1:-}" == "--upload" ]]; then
  UPLOAD="${2:?usage: $0 --upload <ssh host>}"
fi

say() { printf '\n== %s\n' "$*"; }

command -v docker >/dev/null || { echo "Docker is not installed (Docker Desktop)"; exit 1; }
docker info >/dev/null 2>&1 || { echo "Docker is not running: start Docker Desktop first"; exit 1; }
mem_gb=$(( $(docker info --format '{{.MemTotal}}') / 1024 / 1024 / 1024 ))
if (( mem_gb < 6 )); then
  echo "Docker has only ${mem_gb} GB memory; give it at least 8 GB"
  echo "(Docker Desktop > Settings > Resources > Memory), then run again."
  exit 1
fi

mkdir -p "$OUT/bike" "$OUT/car"
cd "$OUT"

if [[ -z "$UPLOAD" || ! -f bike/switzerland.osrm.hsgr ]]; then
  say "1/4 map (OpenStreetMap, Geofabrik)"
  curl -fL --retry 3 -o switzerland.osm.pbf.part -z switzerland.osm.pbf "$PBF_URL" \
    && { [[ -s switzerland.osm.pbf.part ]] && mv switzerland.osm.pbf.part switzerland.osm.pbf || rm -f switzerland.osm.pbf.part; }
  ls -lh switzerland.osm.pbf

  if [[ ! -f elevation.asc || -n "${FORCE_DEM:-}" ]]; then
    say "2/4 elevation (swisstopo swissALTIRegio), once"
    read -r lon0 lat0 lon1 lat1 <<<"$BBOX"
    # read only the needed parts of the online file, reproject to WGS84,
    # decimetres as whole numbers, one row per line
    docker run --rm -v "$OUT:/data" "$GDAL_IMAGE" sh -c "
      gdalwarp -q -overwrite -t_srs EPSG:4326 -te $lon0 $lat0 $lon1 $lat1 -tr $RES $RES \
        -r bilinear -ot Float32 -dstnodata -9999 -co COMPRESS=DEFLATE \
        /vsicurl/$DEM_URL /data/elevation.tif &&
      gdal_translate -q -of AAIGrid -ot Int32 -scale 0 10000 0 100000 -a_nodata -99990 \
        /data/elevation.tif /data/elevation.grid"
    # header -> .meta (grid points at cell centres), values -> .asc
    header=$(grep -c '^[A-Za-z]' <(head -n 8 elevation.grid))
    awk -v n="$header" 'NR<=n {k=tolower($1); v[k]=$2}
      END {cs=v["cellsize"]; lon0=v["xllcorner"]+cs/2; lat1=v["yllcorner"]+v["nrows"]*cs-cs/2;
           printf "%.9f %.9f %.9f %.9f %d %d\n", lon0, lon0+(v["ncols"]-1)*cs,
                  lat1-(v["nrows"]-1)*cs, lat1, v["nrows"], v["ncols"]}' elevation.grid > elevation.meta
    tail -n "+$((header + 1))" elevation.grid > elevation.asc
    rm -f elevation.grid elevation.grid.aux.xml elevation.prj elevation.tif
    echo "elevation grid: $(cat elevation.meta)"
  fi

  NET_PBF=switzerland.osm.pbf
  if [[ -n "$REGION" ]]; then
    say "region $REGION"
    docker run --rm -v "$OUT:/data" debian:bookworm-slim sh -c "
      apt-get update -qq && apt-get install -y -qq osmium-tool >/dev/null &&
      osmium extract --overwrite --strategy smart -b $REGION /data/switzerland.osm.pbf -o /data/region.osm.pbf"
    NET_PBF=region.osm.pbf
    ls -lh region.osm.pbf
  fi
  rm -f bike/switzerland.* car/switzerland.*        # old networks

  # (file names stay switzerland.osrm*, also for a region: the server
  # configuration does not change)
  say "3/4 cargo bike network (with hills)"
  ln -f "$NET_PBF" bike/switzerland.osm.pbf
  docker run --rm -v "$OUT:/data" -v "$HERE/cargobike.lua:/opt/cargobike.lua:ro" \
    -e OSRM_ELEVATION=/data/elevation -e CARGO_MASS_KG -e CARGO_POWER_W -e CARGO_ROLL_N \
    -e CARGO_MAX_DOWN_KMH -e CARGO_STEEP -e CARGO_STEEP_FACTOR -e CARGO_WIDTH_M \
    "$OSRM_IMAGE" sh -c "
      osrm-extract -p /opt/cargobike.lua /data/bike/switzerland.osm.pbf &&
      osrm-contract /data/bike/switzerland.osrm"
  rm -f bike/switzerland.osm.pbf

  say "4/4 car network"
  ln -f "$NET_PBF" car/switzerland.osm.pbf
  docker run --rm -v "$OUT:/data" "$OSRM_IMAGE" sh -c "
      osrm-extract -p /opt/car.lua /data/car/switzerland.osm.pbf &&
      osrm-contract /data/car/switzerland.osrm"
  rm -f car/switzerland.osm.pbf

  say "done"
  du -sh bike car
fi

if [[ -n "$UPLOAD" ]]; then
  say "upload to $UPLOAD:/srv/osrm (1-3 GB, takes a while)"
  ssh "$UPLOAD" 'rm -rf /srv/osrm/next && mkdir -p /srv/osrm/next'
  scp -r bike car "$UPLOAD:/srv/osrm/next/"
  say "switch the server to the new networks"
  ssh -t "$UPLOAD" 'set -e; cd /srv/osrm; rm -rf prev; mkdir prev
    for d in bike car; do if [ -d $d ]; then mv $d prev/; fi; mv next/$d $d; done
    cd /srv/tour-tool && sudo docker compose up -d --force-recreate osrm-bike osrm-car
    echo "previous networks kept in /srv/osrm/prev (delete when the new ones work)"'
fi

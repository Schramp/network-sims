#!/usr/bin/env bash
# Benchmark Signal-Server (Schramp fork of W3AXL, GPL-2.0) with AHN 5 m terrain in LIDAR mode on a worker.
# Usage: signalserver_bench.sh <ahn_utm_geotiff>
set -euo pipefail
DEM=${1:-/work/ahn5_ypenburg/ahn_dtm_5m_utm31.tif}
LAT=${SITE_LAT:-52.0454} LON=${SITE_LON:-4.3584} R=${RADIUS_KM:-5}
export DEBIAN_FRONTEND=noninteractive
apt-get -qq install -y g++ cmake libbz2-dev zlib1g-dev libspdlog-dev imagemagick gdal-bin >/dev/null
cd /work
# Schramp fork = W3AXL + ITM/ITWOM Release fix (W3AXL#5). Switch back to W3AXL once that is merged.
SS_REPO=${SS_REPO:-https://github.com/Schramp/Signal-Server.git}
[ -d Signal-Server ] || git clone -q --depth 1 "$SS_REPO"
if [ ! -x Signal-Server/build/signalserver ]; then
  mkdir -p Signal-Server/build && (cd Signal-Server/build && cmake -DCMAKE_BUILD_TYPE=Release ../src >/dev/null && make -s -j"$(nproc)" >/dev/null)
fi
SS=/work/Signal-Server/build/signalserver
ln -sf "$SS" /work/Signal-Server/build/signalserverLIDAR      # LIDAR mode is selected by binary name
# Terrain: WGS84 ESRI ASCII grid with square cells (0.000045 deg = 5 m north-south, ~3.1 m east-west).
ASC=/work/ahn5_ypenburg/ahn_dtm_5m_wgs84.asc
[ -s "$ASC" ] || gdalwarp -q -overwrite -t_srs EPSG:4326 -tr 0.000045 0.000045 -r bilinear -dstnodata -9999 \
                   -of AAIGrid "$DEM" "$ASC"
head -6 "$ASC"
mkdir -p /work/ss_out && cd /work/ss_out
run() {  # name model resample
  local name=$1 pm=$2 rs=$3 extra=()
  [ "$rs" -gt 1 ] && extra=(-resample "$rs")
  local t0=$(date +%s.%N)
  /work/Signal-Server/build/signalserverLIDAR -lid "$ASC" -lat "$LAT" -lon "$LON" -txh 30 -f 1800 -erp 20 \
     -rxh 1.5 -m -dbm -rt -150 -R "$R" -pm "$pm" "${extra[@]}" -o "bench_$name" >/dev/null 2>&1 || echo "  ($name: exit $?)"
  local t1=$(date +%s.%N)
  printf '%-28s %8.1f s  %s\n' "$name" "$(echo "$t1 - $t0" | bc)" "$(identify -format '%wx%h' bench_$name.ppm 2>/dev/null || echo no-image)"
}
echo "radius ${R} km, threads: default (multi-threaded)"
run itm_native        1 1
run fspl_native       7 1
run cost_hata_native  6 1
run itm_resample5     1 5

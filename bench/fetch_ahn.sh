#!/usr/bin/env bash
# Fetch AHN DTM (0.5 m, PDOK WCS) resampled server-side to RES m (default 5), reproject to UTM 31N for crc-covlib, fill gaps.
# Usage: fetch_ahn.sh <xmin> <ymin> <xmax> <ymax> (RD New metres) <outdir>
set -euo pipefail
X0=$1 Y0=$2 X1=$3 Y1=$4 OUT=$5 RES=${RES:-5}
SCALE=$(python3 -c "print(0.5/$RES)")
command -v gdalwarp >/dev/null || DEBIAN_FRONTEND=noninteractive apt-get -qq install -y gdal-bin >/dev/null
mkdir -p "$OUT" /work/tmp
TMP=/work/tmp/ahn_rd_${RES}m.tif
# WCS limits request size: fetch in 5 km tiles, then mosaic.
tiles=()
for ((x=X0; x<X1; x+=5000)); do for ((y=Y0; y<Y1; y+=5000)); do
  f=/work/tmp/ahn_${RES}m_${x}_${y}.tif; tiles+=("$f")
  [ -s "$f" ] || curl -sSf --max-time 300 -o "$f" \
    "https://service.pdok.nl/rws/ahn/wcs/v1_0?SERVICE=WCS&VERSION=2.0.1&REQUEST=GetCoverage&COVERAGEID=dtm_05m&SUBSET=x($x,$((x+5000)))&SUBSET=y($y,$((y+5000)))&FORMAT=image/tiff&SCALEFACTOR=${SCALE}"
done; done
gdal_merge.py -q -o "$TMP" -a_nodata 3.4028234663852886e+38 "${tiles[@]}" 2>/dev/null || gdal_merge -q -o "$TMP" "${tiles[@]}"
gdal_fillnodata.py -q -md 100 "$TMP" /work/tmp/ahn_filled_${RES}m.tif 2>/dev/null || gdal_fillnodata -q -md 100 "$TMP" /work/tmp/ahn_filled_${RES}m.tif
gdalwarp -q -overwrite -s_srs EPSG:28992 -t_srs EPSG:32631 -tr $RES $RES -r bilinear -dstnodata -9999 \
  -co COMPRESS=DEFLATE /work/tmp/ahn_filled_${RES}m.tif "$OUT/ahn_dtm_${RES}m_utm31.tif"
gdalinfo "$OUT/ahn_dtm_${RES}m_utm31.tif" | grep -E "Size is|Pixel Size|UTM|Minimum|NoData" | head
gdalinfo -stats "$OUT/ahn_dtm_${RES}m_utm31.tif" | grep -E "STATISTICS_(MINIMUM|MAXIMUM|MEAN|VALID_PERCENT)"

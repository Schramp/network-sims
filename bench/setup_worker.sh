#!/usr/bin/env bash
# Runs on a fresh worker: build crc-covlib, fetch one Copernicus DEM tile (N52 E005, public AWS open data).
set -euo pipefail
export DEBIAN_FRONTEND=noninteractive
apt-get -qq install -y build-essential git libtiff-dev libgeographiclib-dev python3-numpy >/dev/null
cd /work
[ -d crc-covlib ] || git clone -q --depth 1 https://github.com/ic-crc/crc-covlib.git
make -s -C crc-covlib rebuild >/dev/null 2>&1 || make -C crc-covlib rebuild 2>&1 | tail -20
mkdir -p dem
T=Copernicus_DSM_COG_10_N52_00_E005_00_DEM
[ -f dem/$T.tif ] || curl -sSfo dem/$T.tif https://copernicus-dem-30m.s3.amazonaws.com/$T/$T.tif
ls -la crc-covlib/python-wrapper/crc_covlib/bin* 2>/dev/null | head; ls -la dem

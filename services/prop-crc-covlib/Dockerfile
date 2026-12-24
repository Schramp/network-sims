# Propagation adapter: crc-covlib. Build context: repository root.
#   docker build -f services/prop-crc-covlib/Dockerfile -t network-sims/prop-crc-covlib .
ARG GDAL_IMAGE=ghcr.io/osgeo/gdal:ubuntu-small-3.10.3

FROM ${GDAL_IMAGE} AS build
ARG CRC_COVLIB_COMMIT=62e7b871e28db6aaa93ab2e3864d9f89dd147a68
RUN apt-get update && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
      build-essential git ca-certificates libtiff-dev libgeographiclib-dev \
 && rm -rf /var/lib/apt/lists/*
RUN git clone -q https://github.com/ic-crc/crc-covlib.git /crc-covlib \
 && git -C /crc-covlib checkout -q ${CRC_COVLIB_COMMIT} \
 && make -s -C /crc-covlib rebuild

FROM ${GDAL_IMAGE}
RUN apt-get update && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
      python3-pip python3-numpy libtiff6 libgeographiclib26 \
 && rm -rf /var/lib/apt/lists/*
COPY --from=build /crc-covlib/python-wrapper /opt/crc-covlib/python-wrapper
COPY --from=build /crc-covlib/LICENSE* /opt/crc-covlib/
COPY contracts /src/contracts
COPY services/prop-crc-covlib /src/adapter
ARG EXTRAS=""
RUN pip install --no-cache-dir --break-system-packages /src/contracts "/src/adapter${EXTRAS}"
ENV PYTHONPATH=/opt/crc-covlib/python-wrapper \
    PYTHONUNBUFFERED=1 \
    CPL_TMPDIR=/tmp \
    ADAPTER_OUTPUT_DIR=/out
EXPOSE 8000
# volumes mounted here inherit this ownership (non-root service user)
RUN mkdir -p /out /cache && chown -R 1000:1000 /out /cache
USER 1000:1000
CMD ["uvicorn", "prop_crc_covlib.app:create_app", "--factory", "--host", "0.0.0.0", "--port", "8000"]

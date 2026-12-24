# Geodata service. Build context: repository root (needs contracts/).
#   docker build -f services/geodata/Dockerfile -t network-sims/geodata .
ARG GDAL_IMAGE=ghcr.io/osgeo/gdal:ubuntu-small-3.10.3
FROM ${GDAL_IMAGE}

RUN apt-get update \
 && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends python3-pip python3-numpy \
 && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY contracts /src/contracts
COPY libs/store /src/store
COPY services/geodata /src/geodata
ARG EXTRAS=""
RUN pip install --no-cache-dir --break-system-packages /src/contracts "/src/store[s3]" "/src/geodata${EXTRAS}"
COPY services/geodata/datasets.yaml /etc/network-sims/datasets.yaml

ENV GEODATA_CATALOGUE=/etc/network-sims/datasets.yaml \
    GEODATA_STORE=local:/data/store \
    PYTHONUNBUFFERED=1 \
    CPL_TMPDIR=/tmp
EXPOSE 8000
# volumes mounted here inherit this ownership (non-root service user)
RUN mkdir -p /data/store && chown -R 1000:1000 /data/store
USER 1000:1000
CMD ["uvicorn", "geodata_service.app:create_app", "--factory", "--host", "0.0.0.0", "--port", "8000"]

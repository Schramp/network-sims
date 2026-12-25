# gui-api: backend for the web UI + static frontend. Build context: repository root.
FROM python:3.12-slim
# rasterio wheels bundle GDAL but link the system expat
RUN apt-get update && apt-get install -y --no-install-recommends libexpat1 && rm -rf /var/lib/apt/lists/*
COPY contracts /src/contracts
COPY libs/linkbudget /src/linkbudget
COPY libs/area /src/area
COPY services/gui-api /src/gui-api
ARG EXTRAS=""
RUN pip install --no-cache-dir /src/contracts /src/linkbudget /src/area "/src/gui-api${EXTRAS}"
ENV PYTHONUNBUFFERED=1 GUI_STATIC=/src/gui-api/static GUI_OVERRIDES_DIR=/data/gui/overrides
RUN mkdir -p /data/gui/overrides && chown -R 1000:1000 /data/gui
USER 1000:1000
WORKDIR /src/gui-api
CMD ["python", "-m", "gui_api.app"]

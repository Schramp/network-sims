# Network-behaviour Monte Carlo adapter. Build context: repository root.
FROM python:3.12-slim
# rasterio wheels bundle GDAL but link the system expat
RUN apt-get update && apt-get install -y --no-install-recommends libexpat1 && rm -rf /var/lib/apt/lists/*
COPY contracts /src/contracts
COPY libs/linkbudget /src/linkbudget
COPY libs/area /src/area
COPY services/nb-mc /src/nb-mc
ARG EXTRAS=""
RUN pip install --no-cache-dir /src/contracts /src/linkbudget /src/area "/src/nb-mc${EXTRAS}"
ENV PYTHONUNBUFFERED=1 ADAPTER_OUTPUT_DIR=/out
EXPOSE 8000
RUN mkdir -p /out && chown -R 1000:1000 /out
USER 1000:1000
WORKDIR /src/nb-mc
CMD ["uvicorn", "nb_mc.app:create_app", "--factory", "--host", "0.0.0.0", "--port", "8000"]

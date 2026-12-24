# Runner sidecar. Build context: repository root.
FROM python:3.12-slim
COPY contracts /src/contracts
COPY libs/store /src/store
COPY services/runner /src/runner
ARG EXTRAS=""
RUN pip install --no-cache-dir /src/contracts "/src/store[s3]" "/src/runner${EXTRAS}"
ENV PYTHONUNBUFFERED=1
# volumes mounted here inherit this ownership (non-root service user)
RUN mkdir -p /cache /data/results /out && chown -R 1000:1000 /cache /data/results /out
USER 1000:1000
CMD ["network-sims-runner"]

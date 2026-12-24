# Orchestrator. Build context: repository root (needs contracts/).
#   docker build -f services/orchestrator/Dockerfile -t network-sims/orchestrator .
FROM python:3.12-slim

WORKDIR /app
COPY contracts /src/contracts
COPY services/orchestrator /src/orchestrator
ARG EXTRAS=""
RUN pip install --no-cache-dir /src/contracts "/src/orchestrator${EXTRAS}"

ENV PYTHONUNBUFFERED=1
EXPOSE 8000
USER 1000:1000
CMD ["uvicorn", "orchestrator.app:create_app", "--factory", "--host", "0.0.0.0", "--port", "8000"]

# ForgeCAD worker / UI image (CadQuery + MeshLib are heavy; expect large build).
FROM python:3.11-slim-bookworm

RUN apt-get update && apt-get install -y --no-install-recommends \
    build-essential curl ca-certificates \
    && rm -rf /var/lib/apt/lists/*

# Deno for fast-rlm
RUN curl -fsSL https://deno.land/install.sh | sh
ENV DENO_INSTALL=/root/.deno
ENV PATH="${DENO_INSTALL}/bin:${PATH}"

WORKDIR /app
COPY requirements.txt temporal_harness/requirements.txt /app/
RUN pip install --no-cache-dir -r requirements.txt \
    && pip install --no-cache-dir -r temporal_harness/requirements.txt \
    && pip install --no-cache-dir temporalio

COPY . /app
ENV PYTHONPATH=/app
ENV FORGECAD_LIVE_TRACE=1

# Default: UI (compose overrides for worker)
EXPOSE 8765
CMD ["python", "ui_server.py"]

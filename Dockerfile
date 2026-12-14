FROM node:22-trixie-slim AS frontend
WORKDIR /ui
COPY frontend/package*.json ./
RUN npm ci --no-audit --no-fund
COPY frontend/ .
RUN npm run build

FROM python:3.12-slim AS base
WORKDIR /srv/field
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
FROM base AS official
RUN pip install --no-cache-dir -r requirements.txt opensearch-mcp-server-py==0.9.0
CMD ["python","-m","mcp_server_opensearch","--transport","stream","--host","0.0.0.0","--port","9900"]
FROM base AS app
RUN apt-get update && apt-get install -y --no-install-recommends subversion ripgrep && rm -rf /var/lib/apt/lists/*
COPY app app
COPY --from=frontend /ui/dist frontend/dist
COPY config config
CMD ["uvicorn","app.main:app","--host","0.0.0.0","--port","8080"]

FROM node:22-trixie-slim AS frontend
WORKDIR /ui
COPY package*.json ./
RUN npm ci --no-audit --no-fund
COPY . .
RUN npm run build

FROM python:3.12-slim AS base
WORKDIR /srv/field
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
COPY --from=repo requirements.txt .
RUN --mount=type=cache,target=/root/.cache/pip pip install -r requirements.txt && pip check
FROM base AS official
RUN --mount=type=cache,target=/root/.cache/pip pip install -r requirements.txt opensearch-mcp-server-py==0.12.0 && pip check
CMD ["python","-m","mcp_server_opensearch","--transport","stream","--host","0.0.0.0","--port","9900"]
FROM base AS app
RUN apt-get update && apt-get install -y --no-install-recommends subversion ripgrep && rm -rf /var/lib/apt/lists/*
COPY --from=repo app/ app/
COPY --from=frontend /ui/dist frontend/dist
COPY --from=repo config/projects.example.json config/projects.json
CMD ["uvicorn","app.main:app","--host","0.0.0.0","--port","8080"]

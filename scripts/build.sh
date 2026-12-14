#!/bin/sh
# Build from an ASCII-only context to support checkout paths with Chinese characters.
set -eu
cd "$(dirname "$0")/.."
stage=$(mktemp -d /tmp/field-log-build.XXXXXX)
trap 'rm -rf "$stage"' EXIT
mkdir -p "$stage/config" "$stage/frontend"
cp Dockerfile compose.yaml requirements.txt .dockerignore "$stage/"
cp -R app "$stage/"
cp -R frontend/*.json frontend/*.ts frontend/index.html frontend/src frontend/public "$stage/frontend/"
cp config/projects.example.json "$stage/config/projects.json"
docker compose --project-directory "$stage" build app official

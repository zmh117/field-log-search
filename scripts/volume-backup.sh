#!/bin/sh
# Run after stopping the project. Restore only to two empty destination volumes.
set -eu
umask 077
mode=${1:?用法：volume-backup.sh save或restore 目录 [Compose项目名]}
dir=${2:?请指定备份目录}
project=${3:-field-log-search}
case "$mode" in save|restore) ;; *) exit 2;; esac
case "$project" in *[!a-zA-Z0-9_-]*|'') exit 2;; esac
if [ -n "$(docker ps -q --filter "label=com.docker.compose.project=$project")" ]; then
    echo "备份或还原前请先停止目标项目。" >&2
    exit 1
fi
mkdir -p "$dir"
for part in app-data search-data; do
    volume="${project}_${part}"
    if [ "$mode" = save ]; then
        docker volume inspect "$volume" >/dev/null
        test ! -e "$dir/$part.tar.gz"
    else
        test -f "$dir/$part.tar.gz"
        gzip -t "$dir/$part.tar.gz"
        docker volume create --label "com.docker.compose.project=$project" --label "com.docker.compose.volume=$part" "$volume" >/dev/null
        docker run --rm -v "$volume:/volume:ro" field-log-search-app:mvp sh -c 'test -z "$(ls -A /volume)"'
    fi
done
for part in app-data search-data; do
    volume="${project}_${part}"
    if [ "$mode" = save ]; then
        docker run --rm -v "$volume:/volume:ro" field-log-search-app:mvp tar czf - -C /volume . > "$dir/$part.tar.gz.tmp"
        mv "$dir/$part.tar.gz.tmp" "$dir/$part.tar.gz"
    else
        docker run --rm -i -v "$volume:/volume" field-log-search-app:mvp tar xzpf - -C /volume < "$dir/$part.tar.gz"
    fi
done

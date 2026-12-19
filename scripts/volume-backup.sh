#!/bin/sh
# Run after stopping the project. Restore only to empty volumes and an empty log directory.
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
host_files="$dir/log-files.tar.gz"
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
if [ "$mode" = save ]; then
    test ! -e "$host_files"
    docker compose -p "$project" run --rm --no-deps -T app sh -ec '
        if test -f /data/.field-log-id; then
            cmp /data/.field-log-id /log-files/.field-log-id
        else
            test ! -e /log-files/.field-log-id
        fi
        tar czf - -C /log-files .
    ' > "$host_files.tmp"
    mv "$host_files.tmp" "$host_files"
else
    if [ -f "$host_files" ]; then
        gzip -t "$host_files"
    elif tar tzf "$dir/app-data.tar.gz" | grep -qx '\./\.field-log-id'; then
        echo "该账本使用宿主机日志目录，缺少 log-files.tar.gz，已停止还原。" >&2
        exit 1
    fi
    docker compose -p "$project" run --rm --no-deps -T app sh -ec 'test -z "$(ls -A /log-files)"'
fi
for part in app-data search-data; do
    volume="${project}_${part}"
    if [ "$mode" = save ]; then
        docker run --rm -v "$volume:/volume:ro" field-log-search-app:mvp tar czf - -C /volume . > "$dir/$part.tar.gz.tmp"
        mv "$dir/$part.tar.gz.tmp" "$dir/$part.tar.gz"
    else
        docker run --rm -i -v "$volume:/volume" field-log-search-app:mvp tar xzpf - -C /volume < "$dir/$part.tar.gz"
    fi
done
if [ "$mode" = restore ]; then
    if [ -f "$host_files" ]; then
        docker compose -p "$project" run --rm --no-deps -T app sh -ec '
            test -z "$(ls -A /log-files)"
            tar xzpf - -C /log-files
            if test -f /data/.field-log-id; then
                cmp /data/.field-log-id /log-files/.field-log-id
            fi
        ' < "$host_files"
    else
        docker compose -p "$project" run --rm --no-deps -T app sh -ec 'test ! -f /data/.field-log-id'
    fi
fi

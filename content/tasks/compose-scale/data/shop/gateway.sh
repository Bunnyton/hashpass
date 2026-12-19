#!/bin/sh
set -eu
for replica in 1 2 3; do
    port=$((8080 + replica))
    config="/tmp/httpd-$port.conf"
    printf 'P:/:http://%s-shopfront-%s:80/\n' "$PROJECT" "$replica" > "$config"
    httpd -f -p "$port" -c "$config" &
done
wait

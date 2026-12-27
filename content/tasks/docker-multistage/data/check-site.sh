#!/bin/sh
set -eu

size=$(docker image inspect -f '{{.Size}}' hp-course/site)
[ "$size" -lt 10000000 ]

# Inspect the image filesystem without starting its server or configuring a network.
dir=$(mktemp -d)
cid=
trap 'if [ -n "$cid" ]; then docker rm -v "$cid" >/dev/null; fi; rm -rf "$dir"' EXIT
cid=$(docker create hp-course/site)
docker export -o "$dir/site.tar" "$cid"
tar -tf "$dir/site.tar" > "$dir/paths"
if grep -Eq '^opt/tools(/|$)' "$dir/paths"; then exit 1; fi
[ "$(grep -Ec '^www/[^/]+\.html$' "$dir/paths")" -ge 321 ]
tar -xOf "$dir/site.tar" www/index.html | grep -q 'Рецепты'

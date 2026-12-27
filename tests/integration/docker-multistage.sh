#!/bin/sh
# Run as student from the docker-multistage course workspace on the host.
set -eu

work=$(mktemp -d)
tag="multistage-qa-$$"
server=
cleanup() {
    if [ -n "$server" ]; then docker rm -f "$server" >/dev/null; fi
    docker image rm "$tag" >/dev/null 2>&1 || :
    rm -rf "$work"
}
trap cleanup EXIT

cp -R "${HP_WORKDIR:-$PWD}/recipes/." "$work/"
cat > "$work/Dockerfile" <<'EOF'
FROM busybox AS base
COPY install-tools.sh /src/
RUN sh /src/install-tools.sh
COPY . /src
RUN sh /src/generate.sh

FROM busybox
COPY --from=base /www /www
EXPOSE 80
CMD ["httpd", "-f", "-p", "80", "-h", "/www"]
EOF
docker build -t "$tag" "$work"

# Foreground runs use the Docker API attach path.
for run in 1 2 3; do
    result=$(docker run --rm "$tag" ls -d /www)
    test "$result" = /www
done
docker run --rm "$tag" sh -ec 'test ! -e /opt/tools; set -- /www/*.html; test "$#" -eq 321'

server=$(docker run -d -p 127.0.0.1::80 "$tag")
address=$(docker port "$server" 80/tcp)
curl --noproxy '*' --retry 5 --retry-connrefused -fsS "http://$address/" > "$work/response"
grep -q 'Рецепты «Пельменя»' "$work/response"

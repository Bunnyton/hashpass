#!/bin/sh
# Docker CLI and Compose talk to the lab's socket-activated Podman API.
set -eu
export DEBIAN_FRONTEND=noninteractive
apt-get update -qq
apt-get install -y -qq --no-install-recommends docker-cli docker-compose podman crun catatonit uidmap \
    netavark aardvark-dns slirp4netns dbus-user-session iptables iproute2 nftables python3 curl >/dev/null
if [ "$(dpkg --print-architecture)" = arm64 ]; then
    apt-get install -y -qq --no-install-recommends buildah >/dev/null
fi
# Both CLIs use the system Podman service inside this lab.
echo 'DOCKER_BUILDKIT=0' >> /etc/environment
echo 'CONTAINER_HOST=unix:///run/docker.sock' >> /etc/environment
systemctl mask netavark-dhcp-proxy.socket
install -D -m 644 /var/tmp/hp-docker/system/socket.conf /etc/systemd/system/podman.socket.d/hashpass.conf
install -D -m 644 /var/tmp/hp-docker/system/images.conf /etc/systemd/system/podman.service.d/images.conf
install -D -m 755 /var/tmp/hp-docker/bin/configure-network /usr/local/lib/hp-docker/configure-network
install -D -m 755 /var/tmp/hp-docker/bin/load-images /usr/local/lib/hp-docker/load-images
install -D -m 755 /var/tmp/hp-docker/bin/netavark /usr/local/lib/hp-docker/network/netavark
install -D -m 644 /var/tmp/hp-docker/bin/publish_ports.py /usr/local/lib/hp-docker/network/publish_ports.py
install -D -m 644 /var/tmp/hp-docker/system/hp-docker-host.service /etc/systemd/system/hp-docker-host.service
install -D -m 644 /var/tmp/hp-docker/system/hp-grade.service /etc/systemd/system/hp-grade.service
systemctl enable podman.socket hp-grade.service >/dev/null
install -D -m 644 /var/tmp/hp-docker/containers.conf /etc/containers/containers.conf.d/hashpass.conf
install -D -m 644 /var/tmp/hp-docker/storage.conf /etc/containers/storage.conf
mkdir -p /usr/local/share/hp-docker/images
cp /var/tmp/hp-docker/images/*.tar.gz /usr/local/share/hp-docker/images/
prepare=/usr/local/lib/hp-docker/prepare-image
install -D -m 755 /var/tmp/hp-docker/bin/prepare-image "$prepare"
images=/usr/local/share/hp-docker/images
"$prepare" "$images/busybox.tar.gz" busybox:latest docker://docker.io/library/busybox@sha256:7e567dff0fbaa48cddc5f52ae5201a7f417436aa20e70c8750814692043dfa38
"$prepare" "$images/alpine.tar.gz" alpine:latest docker://docker.io/library/alpine@sha256:294b683cb724975bec92580e1e685676bd4b50bda910ddb8c51d4cabeaec77e6
rm -rf /var/tmp/hp-docker

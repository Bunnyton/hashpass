#!/bin/sh
# Docker для заданий: пакеты Debian + rootless-демон студента (служба пользователя, запускается
# при загрузке благодаря linger) + сокет по стандартному адресу /var/run/docker.sock, так что
# docker работает и без sudo, и с ним. Образы — из /usr/local/share/hp-docker/images.
set -eu
export DEBIAN_FRONTEND=noninteractive
apt-get update -qq
apt-get install -y -qq docker.io docker-cli docker-buildx rootlesskit slirp4netns uidmap fuse-overlayfs \
    dbus-user-session iptables curl >/dev/null
if [ "$(dpkg --print-architecture)" = arm64 ]; then
    apt-get install -y -qq --no-install-recommends buildah netavark >/dev/null
fi
# системный (root) демон не нужен и не поднимется: сеть машины общая с хостом
systemctl disable docker.service docker.socket containerd.service >/dev/null 2>&1
systemctl mask docker.service docker.socket containerd.service >/dev/null 2>&1
grep -q '^student:' /etc/subuid || echo student:100000:65536 >> /etc/subuid
grep -q '^student:' /etc/subgid || echo student:100000:65536 >> /etc/subgid
mkdir -p /var/lib/systemd/linger && touch /var/lib/systemd/linger/student
install -D -m 644 /var/tmp/hp-docker/user/docker.service /etc/systemd/user/docker.service
install -D -m 755 /var/tmp/hp-docker/bin/load-images /usr/local/lib/hp-docker/load-images
install -D -m 755 /var/tmp/hp-docker/bin/runc /usr/local/lib/hp-docker/bin/runc
mkdir -p /home/student/.config/systemd/user/default.target.wants
ln -sf /etc/systemd/user/docker.service /home/student/.config/systemd/user/default.target.wants/docker.service
# Консоль запрещает keyctl (связки ключей не разделены между контейнерами и хостом), а runc по
# умолчанию заводит каждому контейнеру свою связку — отключаем это в рантайме демона.
install -D -m 644 /var/tmp/hp-docker/daemon.json /home/student/.config/docker/daemon.json
chown -R student:student /home/student/.config
install -D -m 644 /var/tmp/hp-docker/system/hp-docker-host.service /etc/systemd/system/hp-docker-host.service
systemctl enable hp-docker-host.service >/dev/null 2>&1
mkdir -p /usr/local/share/hp-docker/images
cp /var/tmp/hp-docker/images/*.tar.gz /usr/local/share/hp-docker/images/
prepare=/usr/local/lib/hp-docker/prepare-image
install -D -m 755 /var/tmp/hp-docker/bin/prepare-image "$prepare"
images=/usr/local/share/hp-docker/images
"$prepare" "$images/busybox.tar.gz" busybox:latest docker://docker.io/library/busybox@sha256:7e567dff0fbaa48cddc5f52ae5201a7f417436aa20e70c8750814692043dfa38
"$prepare" "$images/alpine.tar.gz" alpine:latest docker://docker.io/library/alpine@sha256:294b683cb724975bec92580e1e685676bd4b50bda910ddb8c51d4cabeaec77e6
rm -rf /var/tmp/hp-docker

---
tags: docker, установка, linux, compose
---
# Установка Docker на Linux

Терминал задания работает на твоём компьютере. Все команды вводи здесь.
Чтобы перечитать инструкцию по страницам, введи `readme`.
Чтобы скопировать команды из файла, открой `less INSTALL.md`.
Клавиша `q` вернёт тебя из `less` в оболочку.

Если Docker уже установлен, выполни команды по очереди:

```sh
docker version
docker compose version
```

Первая покажет разделы Client и Server с компонентом Engine.
Вторая покажет версию Compose. Если обе сработали, установка завершена.

---

## Подготовь Debian или Ubuntu

Для установки потребуются интернет, sudo и система с systemd.
Узнай дистрибутив и кодовое имя выпуска:

```sh
. /etc/os-release
echo "$ID ${UBUNTU_CODENAME:-$VERSION_CODENAME}"
```

Команды установки ниже подходят для поддерживаемых выпусков Debian и Ubuntu.
Для другой системы выбери инструкцию своего дистрибутива в документации Docker.

## Добавь ключ Docker

```sh
repo="https://download.docker.com/linux/$ID"
suite=${UBUNTU_CODENAME:-$VERSION_CODENAME}
key=/etc/apt/keyrings/docker.asc
sudo apt-get update
sudo apt-get install ca-certificates curl
sudo install -d -m 0755 /etc/apt/keyrings
sudo curl -fsSL "$repo/gpg" -o "$key"
sudo chmod 0644 "$key"
```

---

## Подключи репозиторий

Продолжай в той же оболочке: здесь уже заданы repo, suite и key.
Скопируй блок целиком, включая последнюю строку SOURCES.

```sh
sources=/etc/apt/sources.list.d/docker.sources
sudo tee "$sources" >/dev/null <<SOURCES
Types: deb
URIs: $repo
Suites: $suite
Components: stable
Architectures: $(dpkg --print-architecture)
Signed-By: $key
SOURCES
```

---

## Установи Engine и Compose

```sh
sudo apt-get update
sudo apt-get install docker-ce docker-ce-cli containerd.io \
  docker-buildx-plugin docker-compose-plugin
sudo systemctl enable --now docker
systemctl is-active docker
```

Ответ `active` означает, что служба запущена.
Если APT сообщает о конфликте пакетов, сверь список в инструкции Docker
для своего дистрибутива перед заменой.

Теперь введи `docker version` под обычной учётной записью.
Когда увидишь версию сервера, проверь плагин командой `docker compose version`.

---

## Если нет доступа к серверу

Курс подключается к системному сокету /var/run/docker.sock.
При ошибке `permission denied` проверь права и группы текущего сеанса:

```sh
ls -l /var/run/docker.sock
id -nG
```

Если сокет принадлежит группе docker, добавь в неё своего пользователя.
Участники этой группы получают права уровня root на компьютере.

```sh
sudo usermod -aG docker "$(id -un)"
```

Выйди из сеанса Linux, войди снова и заново открой задание.
Проверь, что в выводе `id -nG` появилась группа docker.

---

## Если команда не сработала

- `docker: command not found` — проверь, установлен ли пакет docker-ce-cli.
- `Cannot connect` — выполни `systemctl status docker`. Журнал службы покажет
  `sudo journalctl -u docker -n 30 --no-pager`.
- Если клиент видит сервер только вне задания, проверь из другого терминала
  тот же сокет: `docker --host unix:///var/run/docker.sock version`.
- Если Docker не узнаёт команду compose, установи пакет docker-compose-plugin.

## Пробный запуск по желанию

```sh
docker run --rm hello-world
```

Docker скачает образ из Docker Hub, запустит контейнер и удалит его после выхода.
Строка `Hello from Docker!` подтвердит запуск. Для загрузки нужен интернет.

## Ссылки

- [Docker Engine для Linux](https://docs.docker.com/engine/install/)
- [Установка на Debian](https://docs.docker.com/engine/install/debian/)
- [Установка на Ubuntu](https://docs.docker.com/engine/install/ubuntu/)
- [Права доступа к Docker Engine](https://docs.docker.com/engine/install/linux-postinstall/)
- [Следующий урок — образ и первый контейнер](/web/wiki/bunnyton/docker-run)

---
tags: docker, установка, linux, compose
---
# Как установить Docker для курса

Терминал задания `docker-install` работает прямо на твоём Linux-компьютере. Все команды ниже вводи в этом терминале. Инструкцию можно перечитать командой `cat INSTALL.md`.
Курс использует системную службу Docker Engine на этой машине. Клиент связывается с ней через файл `/var/run/docker.sock`.

## Если Docker уже установлен

Выполни обе команды под своей обычной учётной записью, без `sudo`:

```sh
docker version
docker compose version
```

Вводи команды по очереди. Если первая показала разделы `Client` и `Server` с компонентом `Engine`, а вторая — версию Compose, задание пройдено. Если команда `docker` не найдена, начни установку ниже. Если вывелся только `Client`, загляни в таблицу в конце.

## Установка на Debian или Ubuntu

Для новой установки понадобятся `sudo` и доступ в интернет. Следующий блок подходит для поддерживаемых выпусков Debian и Ubuntu с systemd. Для другого дистрибутива выбери свою систему на странице Docker, установи Engine и плагин Compose, затем переходи к настройке доступа. [Docker Engine для Linux](https://docs.docker.com/engine/install/).

**1. Подключи репозиторий Docker.** Скопируй блок целиком. Он прочитает название и версию дистрибутива, добавит ключ подписи Docker и привяжет его к этому репозиторию.

```sh
(
  set -eu
  . /etc/os-release
  case "$ID" in
    debian) suite=$VERSION_CODENAME ;;
    ubuntu) suite=${UBUNTU_CODENAME:-$VERSION_CODENAME} ;;
    *) echo "Выбери инструкцию Docker для своего дистрибутива"; exit 1 ;;
  esac
  repo="https://download.docker.com/linux/$ID"
  sudo apt-get update
  sudo apt-get install ca-certificates curl
  sudo install -d -m 0755 /etc/apt/keyrings
  sudo curl -fsSL "$repo/gpg" -o /etc/apt/keyrings/docker.asc
  sudo chmod 0644 /etc/apt/keyrings/docker.asc
  sudo tee /etc/apt/sources.list.d/docker.sources >/dev/null <<SOURCES
Types: deb
URIs: $repo
Suites: $suite
Components: stable
Architectures: $(dpkg --print-architecture)
Signed-By: /etc/apt/keyrings/docker.asc
SOURCES
  sudo apt-get update
)
```

**2. Установи пакеты и запусти службу.** Пакет `docker-ce` содержит Engine, `docker-ce-cli` — клиент, а `docker-compose-plugin` добавляет команду `docker compose`.

```sh
sudo apt-get install docker-ce docker-ce-cli containerd.io docker-buildx-plugin docker-compose-plugin
sudo systemctl enable --now docker
systemctl is-active docker
```

Ожидаемый ответ — `active`. Если APT сообщает о конфликте с ранее установленными пакетами, сверь список для своего выпуска перед заменой. [Инструкция для Debian](https://docs.docker.com/engine/install/debian/) · [Инструкция для Ubuntu](https://docs.docker.com/engine/install/ubuntu/).

## Доступ для твоего пользователя

Если `docker version` сообщает `permission denied` при обращении к сокету, предоставь своей учётной записи доступ через группу `docker`. Члены группы получают права уровня root на этой машине. [Права доступа к Docker Engine](https://docs.docker.com/engine/install/linux-postinstall/).

```sh
sudo usermod -aG docker "$(id -un)"
```

Выйди из сеанса Linux и войди снова, затем заново открой терминал и HashPass. В выводе `id -nG` теперь должна быть группа `docker`.

## Проверка установки

В терминале задания введи `docker version` без `sudo`. Когда HashPass засчитает первый шаг, введи `docker compose version` для второго.

## Пробный запуск контейнера по желанию

```sh
docker --host unix:///var/run/docker.sock run --rm hello-world
```

При первом запуске Docker загрузит небольшой образ из Docker Hub. Строка `Hello from Docker!` означает, что служба создала контейнер, запустила программу и вернула вывод. Ключ `--rm` удалит пробный контейнер после завершения.

## Если команда не сработала

| Что видишь | Что проверить |
|---|---|
| `docker: command not found` | Установлен ли пакет клиента `docker-ce-cli`. |
| `Cannot connect to the Docker daemon` | Проверь `systemctl status docker` и `ls -l /var/run/docker.sock`. Если служба не запускается, последние сообщения покажет `sudo journalctl -u docker -n 30 --no-pager`. |
| `permission denied` при доступе к сокету | Сверь группу файла в `ls -l /var/run/docker.sock` с группами **текущего сеанса** в `id -nG`. После добавления пользователя в группу нужен новый вход. |
| Docker работает в другом терминале, а задание не видит сервер | В другом терминале выполни `docker --host unix:///var/run/docker.sock version`, чтобы проверить тот же сокет, который использует курс. |
| Docker не знает команду `compose` | На Debian и Ubuntu с подключённым репозиторием Docker установи плагин командой `sudo apt-get install docker-compose-plugin`. |
| Ошибка скачивания `hello-world` | Если раздел `Server` уже виден, проверь доступ машины к Docker Hub. Пробному запуску нужен образ. |

Следующий урок — [образ и первый контейнер](/web/wiki/bunnyton/docker-run).

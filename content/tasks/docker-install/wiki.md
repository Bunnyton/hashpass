---
tags: docker, установка, linux, compose
---
# Установка Docker

Вводи по одной строке прямо здесь. Если Docker и Compose
уже установлены, переходи к двум командам проверки.

```sh
curl -fsSL https://get.docker.com -o get-docker.sh
sudo sh get-docker.sh
sudo systemctl enable --now docker
sudo usermod -aG docker "$USER"
```

После установки выйди из учётной записи, войди снова
и открой это задание. Для проверки введи по очереди:

```sh
docker ps
docker compose ls
```

## Подробнее

Официальный установщик Docker сам определяет поддерживаемый дистрибутив и устанавливает Docker Engine и плагин Compose. Команда `systemctl` запускает службу. Группа `docker` даёт твоей учётной записи права уровня root на этой машине. Новый вход нужен, чтобы эти права появились у HashPass.

При проверке обе команды могут показать пустые таблицы. Это нормально: сразу после установки контейнеров и проектов Compose ещё может не быть.

## Источники

- [Установка официальным скриптом Docker](https://docs.docker.com/engine/install/ubuntu/#install-using-the-convenience-script)
- [Запуск службы и доступ без sudo](https://docs.docker.com/engine/install/linux-postinstall/)

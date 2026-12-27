---
tags: docker, установка, linux, compose
---
# Установка и проверка Docker

В обычном терминале хоста выполни по очереди:

```sh
curl -fsSL https://get.docker.com | sudo sh
sudo docker run --rm hello-world
```

Если Docker уже установлен, начни со второй команды. При первом запуске Docker скачает образ. Сообщение `Hello from Docker!` означает, что контейнер запустился.

В задании выполни `docker ps` и `docker compose ls`. Если появится `permission denied`, открой `./docker-docs/guide` и выбери «После установки». Там описана настройка доступа для твоей учётной записи.

[Установка Docker Engine](https://docs.docker.com/engine/install/) · [После установки](https://docs.docker.com/engine/install/linux-postinstall/).

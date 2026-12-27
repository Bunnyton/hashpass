---
tags: docker, установка, linux, compose
---
# Установка и проверка Docker

Открой отдельный терминал хоста — компьютера, на котором ты запустил HashPass. Установи там Docker и запусти тестовый контейнер:

```sh
curl -fsSL https://get.docker.com | sudo sh
sudo docker run --rm hello-world
sudo usermod -aG docker "$USER"
```

Если Docker уже установлен, начни со второй команды. При первом запуске Docker скачает образ. Сообщение `Hello from Docker!` означает, что контейнер запустился. Последняя команда даёт твоей учётной записи доступ к движку через группу `docker`.

Вернись в терминал задания. HashPass увидит новое членство в группе в этом же сеансе. В Debian выполни `docker ps` и `docker compose ls`. Первая команда показывает работающие контейнеры хоста, вторая — его проекты Compose. Если списки пусты, проверь, что обе команды вывели заголовки таблиц.

[Установка Docker Engine](https://docs.docker.com/engine/install/) · [После установки](https://docs.docker.com/engine/install/linux-postinstall/).

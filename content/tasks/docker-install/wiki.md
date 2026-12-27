---
tags: docker, установка, linux, compose
---
# Установка Docker на Linux

В отдельном терминале своего компьютера установи Docker официальным скриптом.
Если Docker уже установлен, пропусти первую команду. Вторая запускает тестовый
контейнер и удаляет его после приветствия `Hello from Docker!`.

```sh
curl -fsSL https://get.docker.com | sudo sh
sudo docker run --rm hello-world
```

Вернись в Debian задания. Проверь список контейнеров командой `docker ps`,
затем список проектов Compose командой `docker compose ls`. Пустые таблицы
с заголовками означают, что обе команды отработали.

Если `docker ps` на хосте без `sudo` сообщает `permission denied` при доступе
к Docker, добавь свою учётную запись в группу: `sudo usermod -aG docker "$USER"`.
Затем повтори `docker ps` в задании.

[Установка Docker Engine](https://docs.docker.com/engine/install/) · [Доступ к Docker без sudo](https://docs.docker.com/engine/install/linux-postinstall/).

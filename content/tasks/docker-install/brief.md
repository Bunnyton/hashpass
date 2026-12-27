# Установка и проверка Docker

В обычном терминале хоста выполни по очереди:

```sh
curl -fsSL https://get.docker.com | sudo sh
sudo docker run --rm hello-world
```

Сообщение `Hello from Docker!` подтверждает запуск контейнера.
Если Docker уже установлен, начни со второй команды.

Затем в задании проверь доступ к Docker и Compose:

```sh
docker ps
docker compose ls
```

# Установка и проверка Docker

Сейчас ты в Debian задания. Открой отдельный терминал хоста — компьютера, на котором ты запустил HashPass. Установи там Docker и запусти тестовый контейнер:

```sh
curl -fsSL https://get.docker.com | sudo sh
sudo docker run --rm hello-world
sudo usermod -aG docker "$USER"
```

Сообщение `Hello from Docker!` подтверждает запуск контейнера. Последняя команда даёт твоей
учётной записи доступ к движку через группу `docker`. Если Docker уже установлен, начни со второй команды.

Вернись в открытый терминал задания. HashPass увидит новое членство в группе. Проверь из Debian, что клиент Docker видит контейнеры и проекты Compose на хосте:

```sh
docker ps
docker compose ls
```

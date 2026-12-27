---
tags: docker, образы, реестры
---
# Публичные реестры Docker-образов

Реестр хранит образы. Адрес в начале имени указывает, к какому реестру обратится Docker.

| Реестр | Пример образа | Как прочитать |
| --- | --- | --- |
| Docker Hub | `docker.io/library/busybox:latest` | Официальный BusyBox. Можно написать просто `busybox`. |
| GitHub Container Registry | `ghcr.io/oras-project/oras:v1.2.3` | Проект oras-project опубликовал образ oras с тегом v1.2.3. |
| Реестр Kubernetes | `registry.k8s.io/pause:3.10` | Образ pause проекта Kubernetes с тегом 3.10. |

## Скачать и запустить

Выполни команды в терминале задания. Docker Engine хоста скачает образ из реестра, а затем запустит контейнер с программой и вернёт её версию.

```sh
docker pull ghcr.io/oras-project/oras:v1.2.3
docker run --rm ghcr.io/oras-project/oras:v1.2.3 version
```

## Посмотреть доступные платформы

```sh
docker manifest inspect registry.k8s.io/pause:3.10
```

Каждая запись в списке описывает вариант образа. Например, `linux/amd64` подходит для обычного 64-разрядного ПК с процессором Intel или AMD, а `linux/arm64` — для Linux на 64-разрядном ARM. Манифест можно прочитать до загрузки слоёв.

## Убрать образ упражнения

```sh
docker rmi ghcr.io/oras-project/oras:v1.2.3
```

Подробнее об именах образов и площадках публикации. [Docker](https://docs.docker.com/reference/cli/docker/image/tag/) · [GitHub](https://docs.github.com/en/packages/working-with-a-github-packages-registry/working-with-the-container-registry) · [Kubernetes](https://kubernetes.io/blog/2023/03/10/image-registry-redirect/)

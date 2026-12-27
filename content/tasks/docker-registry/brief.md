# Откуда Docker берёт образ

Когда ты вводишь docker pull busybox, Docker обращается к Docker Hub.
Полное имя этого образа — docker.io/library/busybox:latest.

    docker.io  /  library  /  busybox  :  latest
    реестр        раздел      образ       тег

Выведи ID образа сначала по короткому имени, затем по полному.
Сравни две строки — Docker нашёл на компьютере один и тот же образ.

    docker image ls -q busybox
    docker image ls -q docker.io/library/busybox:latest

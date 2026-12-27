# Реестр Kubernetes

Kubernetes публикует свои образы на registry.k8s.io.
Прочитай список доступных вариантов прямо в реестре:

    docker manifest inspect registry.k8s.io/pause:3.10

В выводе найди поля os и architecture. Команда запрашивает описание
образа. Его слои остаются в реестре.

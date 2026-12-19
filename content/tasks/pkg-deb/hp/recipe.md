# Рецепт своего пакета

`~/pelmeni` — исходники, их не трогай. Пакет собирается в **отдельном** каталоге — пусть
`~/pelmeni-pkg`. Четыре шага:

**1. Каталоги** — как у `sl`, только программа пойдёт в `usr/bin`:

```sh
mkdir -p ~/pelmeni-pkg/DEBIAN ~/pelmeni-pkg/usr/bin
```

**2. Программа** — копия из исходников:

```sh
cp ~/pelmeni/pelmeni ~/pelmeni-pkg/usr/bin/
```

**3. Паспорт** — возьми паспорт `sl` за образец и перепиши его под себя:

```sh
cp ~/sl/DEBIAN/control ~/pelmeni-pkg/DEBIAN/control
vim ~/pelmeni-pkg/DEBIAN/control
```

| Строка у sl | Что сделать |
|---|---|
| `Package: sl` | `Package: pelmeni` |
| `Version: 5.02-…` | `Version: 1.0` |
| `Architecture: amd64` или `arm64` | `Architecture: all` — pelmeni скрипт, ему всё равно, какой процессор |
| `Maintainer: …` | своё имя и почта: `Maintainer: Вася <vasya@example.com>` |
| `Depends: libc6 …` | `Depends: figlet` — pelmeni рисует им заголовок |
| `Description: …` и строки под ней с пробелом в начале | одна строка: `Description: сколько варить пельменей` |
| `Source`, `Installed-Size`, `Homepage` | удалить — это про sl |
| `Section`, `Priority` | можно оставить как есть |

**4. Упаковка:**

```sh
cd ~ && dpkg-deb --root-owner-group --build pelmeni-pkg pelmeni_1.0_all.deb
```

`--root-owner-group` — файлы в пакете будут принадлежать root, а не тебе.

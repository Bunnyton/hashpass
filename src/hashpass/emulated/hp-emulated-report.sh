#!/bin/sh
# hashpass, x86_64 images on another processor (qemu-user): write what did not start, and how man
# fares, for the host to show. Never fails: a missing journal or a crashing man is the news.
sleep 20
{
    echo "## failed units"
    systemctl --failed --no-legend --plain 2>&1
    echo "## man"
    man -P cat man >/dev/null 2>/tmp/hp-man.err; echo "без выключателя: exit=$?"; tail -3 /tmp/hp-man.err
    MAN_DISABLE_SECCOMP=1 /usr/bin/man -P cat man >/dev/null 2>/tmp/hp-man.err
    echo "MAN_DISABLE_SECCOMP=1: exit=$?"; tail -3 /tmp/hp-man.err
    MAN_DISABLE_SECCOMP=1 /lib64/ld-linux-x86-64.so.2 /usr/bin/man -P cat man >/dev/null 2>/tmp/hp-man.err
    echo "через загрузчик (без профиля AppArmor хоста): exit=$?"; tail -3 /tmp/hp-man.err
    echo "профиль: $(cat /proc/self/attr/current 2>/dev/null)"
    # Root logging in as the console user: normally passwordless (pam_rootok). On a Mac VM
    # with Rosetta (2026-11-20) su died here with «Authentication failure» -- PAM broke inside
    # the translated binary; hp-console now logs in through runuser under emulation. This
    # probe keeps the pair visible in every report, before it can surprise a console again.
    # timeout: a broken PAM must not hang the report (stdin is /dev/null, but belt and braces).
    probe=$(id student >/dev/null 2>&1 && echo student || echo root)
    echo "## login"
    timeout 10 su - "$probe" -s /bin/true >/dev/null 2>/tmp/hp-login.err
    echo "su $probe: exit=$?"; tail -2 /tmp/hp-login.err
    timeout 10 runuser - "$probe" -s /bin/true >/dev/null 2>/tmp/hp-login.err
    echo "runuser $probe: exit=$?"; tail -2 /tmp/hp-login.err
    echo "## system"
    uname -a
    echo "page size: $(getconf PAGESIZE)"
    echo "## errors"
    journalctl -b -p err --no-pager -n 200 2>&1 || echo "журнал недоступен"
} > /var/log/hp-emulated-report.txt 2>&1
exit 0

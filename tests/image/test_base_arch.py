"""Architecture checks for new bases, reused bases and release archives."""
import io
import tarfile
from pathlib import Path

import pytest

from hashpass.image import base


def _elf(machine: int) -> bytes:
    return b"\x7fELF\x02\x01\x01" + bytes(9) + b"\x03\x00" + machine.to_bytes(2, "little")


def _rootfs(tmp_path: Path, machine: int) -> Path:
    tar = tmp_path / "custom-root.tar"
    binary = _elf(machine)
    with tarfile.open(tar, "w") as archive:
        member = tarfile.TarInfo("./usr/bin/dpkg")
        member.size = len(binary)
        archive.addfile(member, io.BytesIO(binary))
    return tar


@pytest.mark.tier1
@pytest.mark.parametrize(("machine", "expected"), [(62, "amd64"), (183, "arm64")])
def test_rootfs_tar_architecture_comes_from_elf(tmp_path, machine, expected):
    assert base.tar_arch(_rootfs(tmp_path, machine)) == expected


@pytest.mark.tier1
def test_build_base_checks_tar_before_touching_destination(tmp_path):
    dest = tmp_path / "base"
    dest.mkdir()
    sentinel = dest / "existing"
    sentinel.touch()
    with pytest.raises(ValueError, match=r"amd64.*arm64"):
        base.build_base(dest, from_tar=_rootfs(tmp_path, 62), arch="arm64")
    assert sentinel.is_file()


@pytest.mark.tier1
def test_base_reuse_checks_systemd_and_carbonyl(tmp_path):
    for file in ("usr/bin/hash", "usr/local/sbin/hp-console", "usr/local/bin/hp-io"):
        path = tmp_path / file
        path.parent.mkdir(parents=True, exist_ok=True)
        path.touch()
    (tmp_path / "home/student").mkdir(parents=True)
    (tmp_path / "etc").mkdir()
    (tmp_path / "etc/hp-base-version").write_text(base.runtime_stamp())
    binaries = [tmp_path / "lib/systemd/systemd", tmp_path / "opt/carbonyl/carbonyl", tmp_path / "usr/bin/python3"]
    for binary in binaries:
        binary.parent.mkdir(parents=True, exist_ok=True)
        binary.write_bytes(_elf(183))
    wrapper = tmp_path / "usr/local/bin/carbonyl"
    assert not base.base_complete(tmp_path, "arm64")
    wrapper.touch()
    wrapper.chmod(0o755)
    assert base.base_complete(tmp_path, "arm64")
    assert not base.base_complete(tmp_path, "amd64")
    binaries[2].write_bytes(_elf(62))
    assert not base.base_complete(tmp_path, "arm64")
    binaries[2].write_bytes(_elf(183))
    binaries[1].write_bytes(_elf(62))
    assert not base.base_complete(tmp_path, "arm64")
    binaries[1].unlink()
    assert not base.base_complete(tmp_path, "arm64")


@pytest.mark.tier1
def test_arm64_carbonyl_download_uses_its_own_pinned_digest(monkeypatch, tmp_path):
    urls = []

    def download(url, timeout) -> io.BytesIO:
        assert timeout
        urls.append(url)
        return io.BytesIO(b"wrong blob")

    monkeypatch.setattr(base.urllib.request, "urlopen", download)
    with pytest.raises(RuntimeError, match="5b75c99138cdabe454935e2c60994adce0bd4571f16e4eecfdf867c59a1197be"):
        base.carbonyl_zip(tmp_path, "arm64")
    assert urls[0].endswith("/carbonyl.linux-arm64.zip")
    assert list(tmp_path.iterdir()) == []

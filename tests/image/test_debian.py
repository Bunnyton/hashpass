"""The author can recover a missing platform without changing an existing input."""
import gzip
import hashlib
import io
import json
import tarfile

import pytest

from hashpass.image import debian


def _rootfs(machine: int) -> bytes:
    output = io.BytesIO()
    with tarfile.open(fileobj=output, mode="w") as archive:
        binary = b"\x7fELF\x02\x01\x01" + bytes(11) + machine.to_bytes(2, "little")
        member = tarfile.TarInfo("usr/bin/dpkg")
        member.size = len(binary)
        archive.addfile(member, io.BytesIO(binary))
    return output.getvalue()


def _digest(data: bytes) -> str:
    return "sha256:" + hashlib.sha256(data).hexdigest()


@pytest.fixture
def registry(monkeypatch):
    tar = _rootfs(183)
    blob = gzip.compress(tar)
    manifest = json.dumps({"layers": [{"digest": _digest(blob), "size": len(blob),
                                      "mediaType": "application/vnd.oci.image.layer.v1.tar+gzip"}]}).encode()
    digest = _digest(manifest)
    monkeypatch.setitem(debian._MANIFESTS, "arm64", digest)  # noqa: SLF001
    urls = {debian._AUTH_ENDPOINT: b'{"token": "anonymous-token"}',  # noqa: SLF001
            debian._REGISTRY + "/manifests/" + digest: manifest,  # noqa: SLF001
            debian._REGISTRY + "/blobs/" + _digest(blob): blob}  # noqa: SLF001

    def request(req, *, timeout) -> io.BytesIO:
        assert timeout
        return io.BytesIO(urls[req.full_url])

    monkeypatch.setattr(debian.urllib.request, "urlopen", request)
    return tar, urls


@pytest.mark.tier1
def test_download_recovers_missing_arm_tar_and_existing_tar_is_offline(registry, tmp_path):
    tar, urls = registry
    dest = tmp_path / "base/rootfs-arm64.tar"
    assert debian.prepare_debian_tar(dest, "arm64") == dest
    assert dest.read_bytes() == tar
    urls.clear()
    assert debian.prepare_debian_tar(dest, "arm64") == dest


@pytest.mark.tier1
@pytest.mark.parametrize("endpoint", ["manifests", "blobs"])
def test_digest_mismatch_leaves_no_cached_file(registry, tmp_path, endpoint):
    _tar, urls = registry
    url = next(url for url in urls if f"/{endpoint}/" in url)
    urls[url] += b"!"
    dest = tmp_path / "rootfs.tar"
    with pytest.raises(RuntimeError, match="SHA-256"):
        debian.prepare_debian_tar(dest, "arm64")
    assert list(tmp_path.iterdir()) == []


@pytest.mark.tier1
def test_wrong_user_tar_is_preserved_without_downloading(tmp_path, monkeypatch):
    dest = tmp_path / "custom.tar"
    tar = _rootfs(62)
    dest.write_bytes(tar)
    monkeypatch.setattr(debian.urllib.request, "urlopen", lambda *_a, **_kw: pytest.fail("unexpected request"))
    with pytest.raises(ValueError, match=r"amd64.*arm64"):
        debian.prepare_debian_tar(dest, "arm64")
    assert dest.read_bytes() == tar


@pytest.mark.tier1
def test_interrupted_network_download_can_be_retried(registry, tmp_path, monkeypatch):
    dest = tmp_path / "rootfs.tar"
    request = debian.urllib.request.urlopen

    def fail(req, *, timeout) -> io.BytesIO:
        if "/blobs/" in req.full_url:
            msg = "connection closed"
            raise OSError(msg)
        return request(req, timeout=timeout)

    with monkeypatch.context() as interrupted:
        interrupted.setattr(debian.urllib.request, "urlopen", fail)
        with pytest.raises(RuntimeError, match="connection closed"):
            debian.prepare_debian_tar(dest, "arm64")
    assert list(tmp_path.iterdir()) == []
    assert debian.prepare_debian_tar(dest, "arm64").read_bytes() == registry[0]


@pytest.mark.tier1
def test_user_tar_arriving_during_download_is_preserved(registry, tmp_path, monkeypatch):
    dest = tmp_path / "rootfs.tar"
    supplied = registry[0] + bytes(512)  # valid user-provided tar with extra trailing padding
    request = debian.urllib.request.urlopen

    def provide(req, *, timeout) -> io.BytesIO:
        if "/blobs/" in req.full_url:
            dest.write_bytes(supplied)
        return request(req, timeout=timeout)

    monkeypatch.setattr(debian.urllib.request, "urlopen", provide)
    assert debian.prepare_debian_tar(dest, "arm64").read_bytes() == supplied

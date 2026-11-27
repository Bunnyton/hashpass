"""Prepare pinned official Debian trixie-slim rootfs archives for author builds."""
import gzip
import hashlib
import http.client
import json
import os
import shutil
import tempfile
import urllib.request
from pathlib import Path

from hashpass.architecture import normalize_arch
from hashpass.image.base import tar_arch

_REGISTRY = "https://registry-1.docker.io/v2/library/debian"
_AUTH_ENDPOINT = "https://auth.docker.io/token?service=registry.docker.io&scope=repository:library/debian:pull"
# docker.io/library/debian:trixie-slim, 2026-11-23.
# Index sha256:8aa5a7bf5a1955bddbe7d74fcdd0b91ab30e74362a8b73af672b0481b35b44a0.
_MANIFESTS = {
    "amd64": "sha256:ab3b3c8c5159eebfca4376430132d53c4d425f869c765ecbe47177a030da575d",
    "arm64": "sha256:65d15c0ac2dd6639a130a05ffaf36b9d60697ef8d07125d79aecaaa9871bc97b",
}
_MANIFEST_TYPE = "application/vnd.oci.image.manifest.v1+json"


def _check_digest(actual: str, expected: str) -> None:
    if f"sha256:{actual}" != expected:
        msg = f"Debian: SHA-256 не совпадает (получен {actual}, ожидается {expected})"
        raise RuntimeError(msg)


def _check_arch(tar: Path, arch: str) -> Path:
    actual = tar_arch(tar)
    if actual != arch:
        msg = f"{tar}: архитектура Debian {actual}, требуется {arch}"
        raise ValueError(msg)
    return tar


def _download_rootfs(arch: str, work: Path) -> Path:
    with urllib.request.urlopen(urllib.request.Request(_AUTH_ENDPOINT), timeout=60) as response:
        token = json.load(response)["token"]
    digest = _MANIFESTS[arch]
    req = urllib.request.Request(f"{_REGISTRY}/manifests/{digest}", headers={"Accept": _MANIFEST_TYPE})  # noqa: S310
    req.add_unredirected_header("Authorization", f"Bearer {token}")
    with urllib.request.urlopen(req, timeout=60) as response:  # noqa: S310
        manifest = response.read()
    _check_digest(hashlib.sha256(manifest).hexdigest(), digest)
    # Each pinned image is FROM scratch with a single gzip-compressed rootfs.
    layer, = json.loads(manifest)["layers"]
    req = urllib.request.Request(f"{_REGISTRY}/blobs/{layer['digest']}")  # noqa: S310
    req.add_unredirected_header("Authorization", f"Bearer {token}")
    blob = work / "layer.gz"
    with urllib.request.urlopen(req, timeout=60) as response, blob.open("wb") as out:  # noqa: S310
        shutil.copyfileobj(response, out)
    with blob.open("rb") as data:
        _check_digest(hashlib.file_digest(data, "sha256").hexdigest(), layer["digest"])
    tar = work / "rootfs.tar"
    with gzip.open(blob, "rb") as data, tar.open("wb") as out:
        shutil.copyfileobj(data, out)
    tar.chmod(0o600)
    return _check_arch(tar, arch)


def prepare_debian_tar(dest: Path, arch: str) -> Path:
    """Reuse the supplied tar offline or atomically publish a verified platform download."""
    arch = normalize_arch(arch)
    if dest.exists():
        return _check_arch(dest, arch)
    dest.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=dest.parent) as work:
        try:
            tar = _download_rootfs(arch, Path(work))
        except (OSError, http.client.HTTPException, EOFError) as exc:
            msg = f"Не удалось скачать Debian trixie-slim {arch} для {dest}: {exc}"
            raise RuntimeError(msg) from exc
        try:
            os.link(tar, dest)  # a concurrent author may already have supplied their own file
        except FileExistsError:
            return _check_arch(dest, arch)
    return dest

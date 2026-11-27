"""Cross-build command construction keeps student runs native and guest binfmt private."""

from pathlib import Path

import pytest

from hashpass import crossbuild


@pytest.mark.tier1
def test_native_and_registered_targets_keep_nspawn_user(monkeypatch):
    options = ["sudo", "systemd-nspawn", "-D", "/rootfs"]
    command = ["sh", "-c", "id -un"]
    monkeypatch.setattr(crossbuild, "native_arch", lambda: "amd64")
    monkeypatch.setattr(crossbuild, "_registered", lambda _arch: True)
    for arch in (None, "amd64", "arm64"):
        assert crossbuild.build_nspawn(options, command, arch=arch, user="student") == [
            *options, "--user=student", *command]


def _translator(tmp_path: Path, program_type: int) -> Path:
    translator = tmp_path / "translator"
    header = bytearray(64)
    header[:6] = b"\x7fELF\x02\x01"
    header[32:40] = (64).to_bytes(8, "little")
    header[54:56] = (56).to_bytes(2, "little")
    header[56:58] = (1).to_bytes(2, "little")
    translator.write_bytes(header + program_type.to_bytes(4, "little") + bytes(52))
    translator.chmod(0o755)
    return translator


@pytest.mark.tier1
def test_foreign_setup_preserves_command_and_user_as_arguments(monkeypatch, tmp_path):
    translator = _translator(tmp_path, 1)  # PT_LOAD
    options = ["sudo", "systemd-nspawn", "-D", "/rootfs", "--bind=/tmp/share:/hp"]
    command = ["sh", "-c", 'printf "%s" "$1"', "sh", "$(not a shell argument)"]
    monkeypatch.setattr(crossbuild, "native_arch", lambda: "amd64")
    monkeypatch.setattr(crossbuild, "_registered", lambda _arch: False)
    monkeypatch.setenv("HASHPASS_QEMU_AARCH64", str(translator))
    result = crossbuild.build_nspawn(options, command, arch="arm64", user="student")
    assert result[:len(options)] == options
    assert "--private-users=identity" in result
    assert "--private-users-ownership=off" in result
    assert "--user=student" not in result
    assert result[-(len(command) + 1):] == ["student", *command]


@pytest.mark.tier1
def test_missing_requested_translator_identifies_target_and_override(monkeypatch, tmp_path):
    monkeypatch.setattr(crossbuild, "native_arch", lambda: "amd64")
    monkeypatch.setattr(crossbuild, "_registered", lambda _arch: False)
    monkeypatch.setenv("HASHPASS_QEMU_AARCH64", str(tmp_path / "missing"))
    with pytest.raises(RuntimeError, match=r"arm64.*HASHPASS_QEMU_AARCH64"):
        crossbuild.build_nspawn(["sudo", "systemd-nspawn"], ["true"], arch="arm64")


@pytest.mark.tier1
def test_dynamic_translator_identifies_needed_static_binary(monkeypatch, tmp_path):
    monkeypatch.setattr(crossbuild, "native_arch", lambda: "amd64")
    monkeypatch.setattr(crossbuild, "_registered", lambda _arch: False)
    monkeypatch.setenv("HASHPASS_QEMU_AARCH64", str(_translator(tmp_path, 3)))  # PT_INTERP
    with pytest.raises(RuntimeError, match="статический"):
        crossbuild.build_nspawn(["sudo", "systemd-nspawn"], ["true"], arch="arm64")


@pytest.mark.tier1
def test_user_data_home_translator_can_build_without_override(monkeypatch, tmp_path):
    monkeypatch.setattr(crossbuild, "native_arch", lambda: "amd64")
    monkeypatch.setattr(crossbuild, "_registered", lambda _arch: False)
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path))
    monkeypatch.delenv("HASHPASS_QEMU_AARCH64", raising=False)
    translator = tmp_path / "hashpass/build-tools/qemu-aarch64"
    monkeypatch.setattr(crossbuild, "_static_executable", lambda path: path == translator)
    result = crossbuild.build_nspawn(["sudo", "systemd-nspawn"], ["true"], arch="arm64")
    assert any(arg.startswith(f"--bind-ro={translator}:") for arg in result)

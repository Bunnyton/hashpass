import os
import subprocess
import tomllib
from pathlib import Path

import pytest

CONFIGURE = (Path(__file__).resolve().parents[2] / "content/tasks/docker-run"
          / "data/docker/bin/configure-network")


@pytest.mark.tier1
def test_course_network_follows_current_mount(tmp_path):
    """The Podman service can restart with different mount restrictions."""
    config = tmp_path / "config"
    env = {**os.environ, "XDG_CONFIG_HOME": str(config),
           "PATH": f"{tmp_path}:{os.environ['PATH']}"}
    findmnt = tmp_path / "findmnt"
    findmnt.write_text('#!/bin/sh\necho "$MOUNT_OPTIONS"\n')
    findmnt.chmod(0o755)
    for options in ("ro,nosuid", "rw,nosuid", "ro,nosuid"):
        subprocess.run([CONFIGURE], env={**env, "MOUNT_OPTIONS": options}, check=True)
        conf = tomllib.loads((config / "containers/containers.conf.d"
                              / "99-hashpass-network.conf").read_text())
        assert conf["containers"]["netns"] == "bridge"
        if options.startswith("ro,"):
            assert conf["containers"]["default_sysctls"] == []
            assert conf["engine"]["service_timeout"] == 0
            assert conf["engine"]["enable_port_reservation"] is False
            assert conf["engine"]["helper_binaries_dir"][0] == "/usr/local/lib/hp-docker/network"
        else:
            assert "engine" not in conf
            assert "default_sysctls" not in conf["containers"]

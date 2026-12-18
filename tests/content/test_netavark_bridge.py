import io
import json
import runpy
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest


@pytest.mark.tier1
def test_rootful_port_failure_rolls_back_all_attached_networks(tmp_path, monkeypatch):
    helper = Path(__file__).resolve().parents[2] / "content/tasks/docker-run/data/docker/bin/netavark"
    # The companion helper may reject a conflicting host port after all veths
    # have been attached. No network from this request should remain attached.
    ports = SimpleNamespace(sync_ports=Mock(side_effect=RuntimeError("port already bound")))
    monkeypatch.setitem(sys.modules, "publish_ports", ports)
    main = runpy.run_path(str(helper))["main"]
    attached = []

    def network(_root, _args, _data, name, op) -> str:
        if op == "setup":
            attached.append(name)
            return json.dumps({name: {}})
        assert attached.pop() == name
        return ""

    monkeypatch.setitem(main.__globals__, "one_network", network)
    payload = {"network_info": {name: {"driver": "bridge"} for name in ("red", "blue")},
               "port_mappings": [{"host_port": 8080, "container_port": 80, "protocol": "tcp", "range": 1}]}
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(payload)))
    with pytest.raises(RuntimeError, match="port already bound"):
        main(["--config", str(tmp_path), "--rootless=false", "setup", "/run/netns/test"])
    assert attached == []

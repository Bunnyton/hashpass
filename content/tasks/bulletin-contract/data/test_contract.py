import json
from pathlib import Path

from status import public_fields


def test_public_contract():
    ticket = json.loads((Path(__file__).parent / "data/ticket.json").read_text())
    allowed = {"service": ticket["service"], "state": ticket["state"]}
    assert public_fields(ticket) == allowed

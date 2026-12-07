from status import public_fields


def test_public_status():
    ticket = {"service": "mail", "state": "delayed", "contact": "internal"}
    assert public_fields(ticket) == {"service": "mail", "state": "delayed"}

from status import public_fields


def test_private_field_stays_internal():
    record = {"service": "dns", "state": "up", "contact": "desk", "shift": "night"}
    assert public_fields(record) == {"service": "dns", "state": "up"}

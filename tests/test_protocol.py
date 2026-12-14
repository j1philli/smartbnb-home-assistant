"""Bridge WebSocket message validation (protocol.py) against the shared JSON schemas."""

from __future__ import annotations

import copy
import unittest

import ha_fakes

ha_fakes.load_integration()

from smartbnb import protocol  # noqa: E402

DEVICE = {
    "entity_id": "light.living_room",
    "friendly_name": "Living room",
    "domain": "light",
    "state": "on",
    "attributes": {"brightness": 180},
}

VALID_CLOUD = {
    "sync_devices": {"type": "sync_devices"},
    "set_whitelist": {"type": "set_whitelist", "payload": ["light.living_room", "climate.main_floor"]},
    "set_whitelist_empty": {"type": "set_whitelist", "payload": []},
    "call_service": {
        "type": "call_service",
        "id": "a1b2c3",
        "payload": {"entity_id": "light.living_room", "action": "turn_on", "data": {"brightness": 128}},
    },
    "call_service_no_data": {
        "type": "call_service",
        "id": "a1b2c3",
        "payload": {"entity_id": "light.living_room", "action": "turn_off"},
    },
}

VALID_HA = {
    "devices": {"type": "devices", "payload": [DEVICE]},
    "devices_empty": {"type": "devices", "payload": []},
    "response": {"type": "response", "id": "a1b2c3", "payload": {"success": True, "state": "on"}},
    "error": {"type": "error", "id": "a1b2c3", "payload": "Entity not allowed"},
}


def _with(message: dict, path: tuple, value) -> dict:
    out = copy.deepcopy(message)
    node = out
    for key in path[:-1]:
        node = node[key]
    node[path[-1]] = value
    return out


def _without(message: dict, path: tuple) -> dict:
    out = copy.deepcopy(message)
    node = out
    for key in path[:-1]:
        node = node[key]
    del node[path[-1]]
    return out


INVALID_CLOUD = {
    "missing type": {"payload": []},
    "type not a string": {"type": 7},
    "type null": {"type": None},
    "unknown type": {"type": "reboot_host"},
    "HA->cloud type sent to HA": VALID_HA["response"],
    "sync_devices extra field": {"type": "sync_devices", "payload": "x"},
    "set_whitelist missing payload": {"type": "set_whitelist"},
    "set_whitelist payload not array": {"type": "set_whitelist", "payload": "light.living_room"},
    "set_whitelist non-string item": {"type": "set_whitelist", "payload": ["light.a", 3]},
    "set_whitelist null item": {"type": "set_whitelist", "payload": [None]},
    "call_service missing id": _without(VALID_CLOUD["call_service"], ("id",)),
    "call_service numeric id": _with(VALID_CLOUD["call_service"], ("id",), 42),
    "call_service missing payload": _without(VALID_CLOUD["call_service"], ("payload",)),
    "call_service payload not object": _with(VALID_CLOUD["call_service"], ("payload",), ["light.a", "turn_on"]),
    "call_service missing entity_id": _without(VALID_CLOUD["call_service"], ("payload", "entity_id")),
    "call_service missing action": _without(VALID_CLOUD["call_service"], ("payload", "action")),
    "call_service entity_id not string": _with(VALID_CLOUD["call_service"], ("payload", "entity_id"), ["light.a"]),
    "call_service action not string": _with(VALID_CLOUD["call_service"], ("payload", "action"), None),
    "call_service data not object": _with(VALID_CLOUD["call_service"], ("payload", "data"), "brightness=1"),
    "call_service data array": _with(VALID_CLOUD["call_service"], ("payload", "data"), [1, 2]),
    "call_service extra payload key": _with(VALID_CLOUD["call_service"], ("payload", "service"), "light.turn_on"),
    "call_service extra top-level key": _with(VALID_CLOUD["call_service"], ("domain",), "lock"),
}

INVALID_HA = {
    "missing type": {"payload": []},
    "type not a string": {"type": ["devices"]},
    "unknown type": {"type": "state_changed", "payload": {}},
    "cloud->HA type sent to cloud": VALID_CLOUD["sync_devices"],
    "devices payload not array": {"type": "devices", "payload": DEVICE},
    "device missing friendly_name": {"type": "devices", "payload": [_without(DEVICE, ("friendly_name",))]},
    "device state not string": {"type": "devices", "payload": [_with(DEVICE, ("state",), 1)]},
    "device extra field": {"type": "devices", "payload": [_with(DEVICE, ("area",), "kitchen")]},
    "device attributes not object": {"type": "devices", "payload": [_with(DEVICE, ("attributes",), [])]},
    "response missing id": _without(VALID_HA["response"], ("id",)),
    "response payload missing state": _without(VALID_HA["response"], ("payload", "state")),
    "response success not boolean": _with(VALID_HA["response"], ("payload", "success"), "true"),
    "response state null": _with(VALID_HA["response"], ("payload", "state"), None),
    "error payload not string": _with(VALID_HA["error"], ("payload",), {"message": "x"}),
    "error missing id": _without(VALID_HA["error"], ("id",)),
}


class CloudMessageTests(unittest.TestCase):
    def test_every_cloud_message_type_has_a_schema_file(self):
        for msg_type, rel in protocol.CLOUD_TO_HA_SCHEMAS.items():
            with self.subTest(msg_type):
                self.assertTrue((protocol.SCHEMAS_ROOT / rel).is_file(), rel)
        self.assertEqual(set(protocol.CLOUD_TO_HA_SCHEMAS), {"sync_devices", "set_whitelist", "call_service", "set_stays"})

    def test_valid_cloud_messages_pass(self):
        for name, message in VALID_CLOUD.items():
            with self.subTest(name):
                protocol.validate_cloud_message(message)

    def test_invalid_cloud_messages_are_rejected(self):
        for name, message in INVALID_CLOUD.items():
            with self.subTest(name), self.assertRaises(Exception):
                protocol.validate_cloud_message(message)

    def test_missing_or_unknown_type_raises_value_error_with_reason(self):
        with self.assertRaisesRegex(ValueError, "missing type"):
            protocol.validate_cloud_message({})
        with self.assertRaisesRegex(ValueError, "Unsupported cloud bridge message type: nope"):
            protocol.validate_cloud_message({"type": "nope"})

    def test_non_object_messages_are_rejected(self):
        for message in ([], "sync_devices", 1, None):
            with self.subTest(repr(message)), self.assertRaises(Exception):
                protocol.validate_cloud_message(message)  # type: ignore[arg-type]

    def test_call_service_data_allows_arbitrary_service_fields(self):
        message = _with(VALID_CLOUD["call_service"], ("payload", "data"), {"temperature": 70, "hvac_mode": "cool"})
        protocol.validate_cloud_message(message)


class HaMessageTests(unittest.TestCase):
    def test_every_ha_message_type_has_a_schema_file(self):
        for msg_type, rel in protocol.HA_TO_CLOUD_SCHEMAS.items():
            with self.subTest(msg_type):
                self.assertTrue((protocol.SCHEMAS_ROOT / rel).is_file(), rel)
        self.assertEqual(set(protocol.HA_TO_CLOUD_SCHEMAS), {"devices", "response", "error", "error_report"})

    def test_valid_ha_messages_pass(self):
        for name, message in VALID_HA.items():
            with self.subTest(name):
                protocol.validate_ha_message(message)

    def test_invalid_ha_messages_are_rejected(self):
        for name, message in INVALID_HA.items():
            with self.subTest(name), self.assertRaises(Exception):
                protocol.validate_ha_message(message)

    def test_missing_or_unknown_type_raises_value_error_with_reason(self):
        with self.assertRaisesRegex(ValueError, "missing type"):
            protocol.validate_ha_message({"payload": []})
        with self.assertRaisesRegex(ValueError, "Unsupported HA bridge message type: pong"):
            protocol.validate_ha_message({"type": "pong"})

    def test_cross_directory_ref_to_api_device_state_resolves(self):
        # HaToCloudDevices.json points at ../api/DeviceState.json; a broken ref would raise here.
        protocol.validate_ha_message({"type": "devices", "payload": [DEVICE, dict(DEVICE, entity_id="fan.bedroom", domain="fan")]})


if __name__ == "__main__":
    unittest.main()

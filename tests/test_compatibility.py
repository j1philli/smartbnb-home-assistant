"""Ensure a particular release can read protocol v1 without the product repository."""

import json
import unittest
from unittest.mock import patch
from pathlib import Path

import ha_fakes

ha_fakes.load_integration()
from smartbnb import protocol  # noqa: E402


class ProtocolCompatibilityTests(unittest.TestCase):
    def test_v1_examples(self):
        fixtures = ha_fakes.TESTS_DIR / "bridge-v1.json"
        if not fixtures.is_file():
            fixtures = (
                ha_fakes.REPO_ROOT / "packages/contracts/compat/bridge-v1/frames.json"
            )
        validators = protocol.validators()
        seen = set()
        for case in json.loads(fixtures.read_text(encoding="utf-8")):
            with self.subTest(schema=case["schema"]):
                message = case["message"]
                validators[case["schema"]].validate(message)
                seen.add(case["schema"])
                if case["schema"].startswith("bridge/CloudToHa"):
                    protocol.validate_cloud_message(message)
                if case["schema"].startswith("bridge/HaToCloud"):
                    protocol.validate_ha_message(message)
        self.assertTrue(set(protocol.HA_TO_CLOUD_SCHEMAS.values()) <= seen)
        self.assertTrue(set(protocol.CLOUD_TO_HA_SCHEMAS.values()) <= seen)

    def test_no_schema_reads_while_handling_messages(self):
        protocol.validators()
        with patch.object(
            Path, "open", side_effect=AssertionError("unexpected disk access")
        ):
            protocol.validate_cloud_message({"type": "sync_devices"})
            protocol.validate_ha_message({"type": "devices", "payload": []})

"""Opt-in error reports sent to SmartBNB."""

from __future__ import annotations

import json
import types
import unittest
from datetime import datetime, timezone
from unittest import mock

import ha_fakes
from ha_fakes import FakeWebSocket, HomeAssistant

ha_fakes.load_integration()

from smartbnb import bridge as bridge_mod  # noqa: E402
from smartbnb import protocol  # noqa: E402
from smartbnb.const import (  # noqa: E402
    CONF_ALLOW_LOCKS,
    CONF_BRIDGE_TOKEN,
    CONF_CLOUD_URL,
    CONF_GUEST_ENTITIES,
    CONF_KEYPAD_LOCKS,
    CONF_REPORT_ERRORS,
)

ENTRY_DATA = {CONF_CLOUD_URL: "https://api.smartbnb.app", CONF_BRIDGE_TOKEN: "brg_live_9f8e7d6c5b4a"}
MANIFEST_VERSION = json.loads((ha_fakes.INTEGRATION_DIR / "manifest.json").read_text(encoding="utf-8"))["version"]


class ErrorReportTestCase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.hass = HomeAssistant()
        self.hass.states.set("light.porch", "off", {"friendly_name": "Porch light"})
        self.clock = [1000.0]
        patch = mock.patch.object(bridge_mod, "time", types.SimpleNamespace(monotonic=lambda: self.clock[0]))
        patch.start()
        self.addCleanup(patch.stop)
        self.ws = FakeWebSocket()
        self.bridge = self.make_bridge(report_errors=True)

    def make_bridge(self, **options) -> bridge_mod.SmartbnbBridge:
        opts = {CONF_GUEST_ENTITIES: ["light.porch"]}
        if "report_errors" in options:
            opts[CONF_REPORT_ERRORS] = options.pop("report_errors")
        opts.update(options)
        return bridge_mod.SmartbnbBridge(self.hass, ENTRY_DATA, opts, entry_id="entry-1")

    def fail_devices_with(self, *errors: BaseException) -> None:
        self.bridge._serialize_devices = mock.Mock(side_effect=list(errors))

    async def sync(self) -> None:
        await self.bridge._handle_message(self.ws, {"type": "sync_devices"})

    def reports(self) -> list[dict]:
        return [m for m in self.ws.sent if m.get("type") == "error_report"]


class ErrorReportTests(ErrorReportTestCase):
    async def test_unexpected_message_handling_error_is_reported(self):
        # A refused guest command is normal operation: answered with an error, not reported.
        await self.bridge._handle_message(self.ws, {"type": "call_service", "id": "r1", "payload": {"entity_id": "light.kitchen", "action": "turn_on"}})
        self.assertEqual([m["type"] for m in self.ws.sent], ["error"])

        self.fail_devices_with(RuntimeError("devices exploded"))
        await self.sync()
        (report,) = self.reports()
        protocol.validate_ha_message(report)
        self.assertEqual(report["payload"]["message"], "RuntimeError: devices exploded")
        self.assertEqual(report["payload"]["version"], MANIFEST_VERSION)
        self.assertIn("Traceback", report["payload"]["traceback"])
        self.assertIn("RuntimeError: devices exploded", report["payload"]["traceback"])

    async def test_nothing_is_sent_when_reporting_is_off(self):
        for bridge in (self.make_bridge(), self.make_bridge(report_errors=False), self.make_bridge(report_errors="true")):
            with self.subTest(options=bridge.report_errors):
                self.bridge = bridge
                self.fail_devices_with(RuntimeError("devices exploded"))
                await self.sync()  # the error is still contained: the connection is not dropped
                self.assertEqual(self.reports(), [])
                self.assertEqual(self.ws.sent, [])

    async def test_tokens_and_url_query_strings_are_removed(self):
        self.fail_devices_with(RuntimeError(
            "GET wss://api.smartbnb.app/api/bridge/ws?token=brg_live_9f8e7d6c5b4a failed; "
            "Authorization: Bearer eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJ4In0.c2lnbmF0dXJlMTIz "
            "api_key=sk_test_abcdef0123456789 bridge_token brg_live_9f8e7d6c5b4a password=hunter2"
        ))
        await self.sync()
        (report,) = self.reports()
        sent = json.dumps(report)
        for secret in ("brg_live_9f8e7d6c5b4a", "eyJhbGciOiJIUzI1NiJ9", "c2lnbmF0dXJlMTIz", "sk_test_abcdef0123456789", "hunter2", "token="):
            self.assertNotIn(secret, sent)
        self.assertIn("wss://api.smartbnb.app/api/bridge/ws?", report["payload"]["message"])
        self.assertIn("<redacted>", report["payload"]["message"])

    async def test_stay_codes_are_removed(self):
        await self.bridge._handle_message(self.ws, {"type": "set_stays", "payload": [
            {"checkin": "2026-12-10T16:00:00Z", "checkout": "2026-12-12T11:00:00Z", "code": "482913"},
        ]})
        self.fail_devices_with(RuntimeError("lock rejected usercode 482913"))
        await self.sync()
        (report,) = self.reports()
        self.assertNotIn("482913", json.dumps(report))

    async def test_long_messages_and_tracebacks_are_truncated(self):
        self.fail_devices_with(RuntimeError("x " * 20000))
        await self.sync()
        (report,) = self.reports()
        protocol.validate_ha_message(report)
        self.assertLessEqual(len(report["payload"]["message"]), 2000)
        self.assertLessEqual(len(report["payload"]["traceback"]), 8000)
        # The end of a traceback (the exception itself) is the useful part, so that is what is kept.
        self.assertTrue(report["payload"]["traceback"].rstrip().endswith("x"))

    async def test_identical_errors_are_sent_once(self):
        self.fail_devices_with(*[RuntimeError("same thing") for _ in range(5)])
        for _ in range(5):
            await self.sync()
        self.assertEqual(len(self.reports()), 1)

    async def test_at_most_ten_reports_an_hour(self):
        self.fail_devices_with(*[RuntimeError(f"failure number {n}") for n in range(25)])
        for _ in range(15):
            await self.sync()
            self.clock[0] += 60
        self.assertEqual(len(self.reports()), 10)

        self.clock[0] += 3600
        for _ in range(3):
            await self.sync()
        self.assertEqual(len(self.reports()), 13)

    async def test_nothing_is_sent_while_disconnected(self):
        self.assertIsNone(self.bridge._ws)
        with mock.patch.object(self.bridge, "_active_code", side_effect=RuntimeError("schedule broke")):
            await self.bridge._async_keypad_tick()
        self.assertEqual(self.ws.sent, [])

    async def test_keypad_scheduler_errors_are_reported(self):
        self.bridge = self.make_bridge(
            report_errors=True, **{CONF_ALLOW_LOCKS: True, CONF_KEYPAD_LOCKS: ["lock.front_door"]}
        )
        self.bridge._ws = self.ws
        with (
            mock.patch.object(bridge_mod, "utcnow", lambda: datetime(2026, 12, 10, tzinfo=timezone.utc)),
            mock.patch.object(self.bridge, "_active_code", side_effect=RuntimeError("schedule broke")),
        ):
            await self.bridge._async_keypad_tick()
        (report,) = self.reports()
        self.assertEqual(report["payload"]["message"], "RuntimeError: schedule broke")
        protocol.validate_ha_message(report)


if __name__ == "__main__":
    unittest.main()

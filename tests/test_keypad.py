"""Per-stay keypad codes: the stay schedule kept in Home Assistant and the codes put on locks."""

from __future__ import annotations

import asyncio
import logging
import unittest
from datetime import datetime, timedelta, timezone
from typing import Any
from unittest import mock

import ha_fakes
from ha_fakes import FakeWebSocket, HomeAssistant, RegistryEntry

ha_fakes.load_integration()

from smartbnb import bridge as bridge_mod  # noqa: E402
from smartbnb import protocol  # noqa: E402
from smartbnb.const import (  # noqa: E402
    CONF_ALLOW_LOCKS,
    CONF_BRIDGE_TOKEN,
    CONF_CLOUD_URL,
    CONF_GUEST_ENTITIES,
    CONF_KEYPAD_LOCKS,
    CONF_KEYPAD_SLOT,
)

ENTRY_DATA = {CONF_CLOUD_URL: "https://api.smartbnb.app", CONF_BRIDGE_TOKEN: "tok_123"}
ENTRY_ID = "entry-1"
STORE_KEY = f"smartbnb.{ENTRY_ID}"
START = datetime(2026, 12, 10, 12, 0, tzinfo=timezone.utc)


def iso(moment: datetime) -> str:
    return moment.isoformat().replace("+00:00", "Z")


STAY_A = {"checkin": iso(START + timedelta(hours=4)), "checkout": iso(START + timedelta(days=2)), "code": "482913"}
STAY_B = {"checkin": iso(START + timedelta(days=3)), "checkout": iso(START + timedelta(days=5)), "code": "7051"}
DURING_A = START + timedelta(hours=5)
BETWEEN = START + timedelta(days=2, hours=1)
DURING_B = START + timedelta(days=4)

KEYPAD_OPTIONS = {
    CONF_ALLOW_LOCKS: True,
    CONF_GUEST_ENTITIES: ["light.porch"],
    CONF_KEYPAD_LOCKS: ["lock.front_door", "lock.back_door"],
    CONF_KEYPAD_SLOT: 12,
}


def make_hass() -> HomeAssistant:
    hass = HomeAssistant()
    hass.states.set("light.porch", "off", {"friendly_name": "Porch light"})
    hass.states.set("lock.front_door", "locked", {"friendly_name": "Front door"})
    hass.states.set("lock.back_door", "locked", {"friendly_name": "Back door"})
    hass.entity_registry.entities["lock.front_door"] = RegistryEntry("lock.front_door", platform="zwave_js")
    hass.entity_registry.entities["lock.back_door"] = RegistryEntry("lock.back_door", platform="august")
    return hass


class KeypadTestCase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.hass = make_hass()
        self.now = [START]
        patch = mock.patch.object(bridge_mod, "utcnow", lambda: self.now[0])
        patch.start()
        self.addCleanup(patch.stop)
        self.bridge = self.make_bridge()
        self.ws = FakeWebSocket()

    def make_bridge(self, options: dict[str, Any] | None = None) -> bridge_mod.SmartbnbBridge:
        return bridge_mod.SmartbnbBridge(
            self.hass, ENTRY_DATA, KEYPAD_OPTIONS if options is None else options, entry_id=ENTRY_ID
        )

    async def settle(self) -> None:
        tasks = list(getattr(self.bridge, "_keypad_tasks", ()))
        if tasks:
            await asyncio.gather(*tasks)

    async def set_stays(self, *stays: dict[str, str]) -> None:
        await self.bridge._handle_message(self.ws, {"type": "set_stays", "payload": list(stays)})
        await self.settle()

    async def tick(self, at: datetime) -> None:
        self.now[0] = at
        await self.bridge._async_keypad_tick(at)

    def zwave_calls(self) -> list[tuple]:
        return [c.args[:3] for c in self.hass.services.async_call.await_args_list if c.args[0] == "zwave_js"]

    def keypad_events(self) -> list[dict[str, Any]]:
        return [e.data for e in self.hass.bus.fired if e.event_type == "smartbnb_keypad_code"]


class StayScheduleTests(KeypadTestCase):
    async def test_set_stays_is_saved_to_home_assistant_storage(self):
        await self.set_stays(STAY_A, STAY_B)
        self.assertEqual(self.hass.storage[STORE_KEY]["stays"], [STAY_A, STAY_B])

    async def test_set_stays_replaces_the_previous_schedule(self):
        await self.set_stays(STAY_A, STAY_B)
        await self.set_stays(STAY_B)
        self.assertEqual(self.hass.storage[STORE_KEY]["stays"], [STAY_B])
        await self.set_stays()
        self.assertEqual(self.hass.storage[STORE_KEY]["stays"], [])

    async def test_invalid_stay_times_keep_the_previous_schedule(self):
        await self.set_stays(STAY_A)
        for bad in (
            {**STAY_B, "checkin": "next tuesday"},
            {**STAY_B, "checkout": "2026-12-15T11:00:00"},  # no UTC offset
            {**STAY_B, "checkout": STAY_B["checkin"]},  # zero-length stay
        ):
            with self.subTest(bad=bad):
                await self.set_stays(STAY_B, bad)
                self.assertEqual(self.hass.storage[STORE_KEY]["stays"], [STAY_A])

    async def test_set_stays_sends_nothing_back(self):
        await self.set_stays(STAY_A)
        self.assertEqual(self.ws.sent, [])
        self.assertIn(STORE_KEY, self.hass.storage)


class KeypadCodeTests(KeypadTestCase):
    async def test_active_stay_code_is_set_on_zwave_locks_and_announced_for_others(self):
        self.now[0] = DURING_A
        await self.set_stays(STAY_A, STAY_B)

        self.assertEqual(self.zwave_calls(), [
            ("zwave_js", "set_lock_usercode", {"entity_id": "lock.front_door", "code_slot": 12, "usercode": "482913"}),
        ])
        # The August lock is not on Z-Wave JS: only the event, for the host's automation.
        self.assertEqual(self.keypad_events(), [
            {"action": "set", "entity_id": "lock.front_door", "slot": 12, "code": "482913"},
            {"action": "set", "entity_id": "lock.back_door", "slot": 12, "code": "482913"},
        ])

    async def test_code_is_cleared_at_checkout_and_the_next_stay_gets_its_own(self):
        self.now[0] = DURING_A
        await self.set_stays(STAY_A, STAY_B)
        self.hass.bus.fired.clear()
        self.hass.services.async_call.reset_mock()

        await self.tick(BETWEEN)
        self.assertEqual(self.zwave_calls(), [
            ("zwave_js", "clear_lock_usercode", {"entity_id": "lock.front_door", "code_slot": 12}),
        ])
        self.assertEqual(self.keypad_events(), [
            {"action": "clear", "entity_id": "lock.front_door", "slot": 12},
            {"action": "clear", "entity_id": "lock.back_door", "slot": 12},
        ])

        self.hass.bus.fired.clear()
        await self.tick(DURING_B)
        self.assertEqual([e["code"] for e in self.keypad_events()], ["7051", "7051"])

    async def test_only_acts_when_the_code_changes(self):
        self.now[0] = DURING_A
        await self.set_stays(STAY_A)
        calls, events = self.hass.services.async_call.await_count, len(self.hass.bus.fired)
        for minutes in range(1, 5):
            await self.tick(DURING_A + timedelta(minutes=minutes))
        await self.set_stays(STAY_A)  # the cloud resends the same schedule on reconnect
        self.assertEqual(self.hass.services.async_call.await_count, calls)
        self.assertEqual(len(self.hass.bus.fired), events)
        self.assertEqual(self.hass.storage[STORE_KEY]["applied"]["lock.front_door"], {"slot": 12, "code": "482913"})

    async def test_no_stay_and_nothing_set_does_nothing(self):
        await self.set_stays(STAY_B)  # starts in the future
        await self.tick(START + timedelta(minutes=1))
        self.assertEqual(self.keypad_events(), [])
        self.assertEqual(self.zwave_calls(), [])
        self.assertEqual(self.hass.storage[STORE_KEY]["stays"], [STAY_B])

    async def test_overlapping_stays_use_the_one_that_started_last(self):
        # Starts while STAY_A is still in progress (e.g. the host shortened STAY_A after booking the next one).
        overlapping = {"checkin": iso(START + timedelta(days=1)), "checkout": iso(START + timedelta(days=4)), "code": "7051"}
        self.now[0] = START + timedelta(days=1, hours=1)
        await self.set_stays(STAY_A, overlapping)
        self.assertEqual({e["code"] for e in self.keypad_events()}, {"7051"})

    async def test_failed_zwave_call_is_retried_on_the_next_check(self):
        self.hass.services.async_call.side_effect = ha_fakes.HomeAssistantError("Node 7 is asleep")
        self.now[0] = DURING_A
        await self.set_stays(STAY_A)
        self.assertNotIn("lock.front_door", self.hass.storage[STORE_KEY]["applied"])
        self.assertNotIn("lock.front_door", [e["entity_id"] for e in self.keypad_events()])

        self.hass.services.async_call.side_effect = None
        await self.tick(DURING_A + timedelta(minutes=1))
        self.assertEqual(self.zwave_calls()[-1][1], "set_lock_usercode")
        self.assertEqual(self.hass.storage[STORE_KEY]["applied"]["lock.front_door"], {"slot": 12, "code": "482913"})

    async def test_changing_the_slot_moves_the_code(self):
        self.now[0] = DURING_A
        await self.set_stays(STAY_A)
        self.hass.services.async_call.reset_mock()
        self.bridge = self.make_bridge({**KEYPAD_OPTIONS, CONF_KEYPAD_LOCKS: ["lock.front_door"], CONF_KEYPAD_SLOT: 20})
        await self.bridge._async_load_schedule()
        await self.tick(DURING_A + timedelta(minutes=1))
        self.assertEqual(self.zwave_calls(), [
            ("zwave_js", "clear_lock_usercode", {"entity_id": "lock.front_door", "code_slot": 12}),
            ("zwave_js", "set_lock_usercode", {"entity_id": "lock.front_door", "code_slot": 20, "usercode": "482913"}),
        ])
        # The back door left the keypad list, so its code is taken off it.
        self.assertIn({"action": "clear", "entity_id": "lock.back_door", "slot": 12}, self.keypad_events())
        self.assertEqual(set(self.hass.storage[STORE_KEY]["applied"]), {"lock.front_door"})

    async def test_turning_locks_off_clears_codes_and_stops_setting_them(self):
        self.now[0] = DURING_A
        await self.set_stays(STAY_A)
        self.hass.bus.fired.clear()
        self.bridge = self.make_bridge({**KEYPAD_OPTIONS, CONF_ALLOW_LOCKS: False})
        self.assertEqual(self.bridge.keypad_locks, [])
        await self.bridge._async_load_schedule()
        await self.tick(DURING_A + timedelta(minutes=1))
        self.assertEqual({e["action"] for e in self.keypad_events()}, {"clear"})
        self.assertEqual(self.hass.storage[STORE_KEY]["applied"], {})

        self.hass.bus.fired.clear()
        await self.tick(DURING_B)
        self.assertEqual(self.keypad_events(), [])

    async def test_codes_are_never_logged_at_info_or_above(self):
        logger = logging.getLogger("smartbnb")
        with self.assertLogs(logger, level="DEBUG") as logs:
            self.now[0] = DURING_A
            await self.set_stays(STAY_A)
            await self.tick(BETWEEN)
            # Invalid set_stays messages are logged too; their codes must not be.
            await self.bridge._handle_message(
                self.ws, {"type": "set_stays", "payload": [{**STAY_B, "code": "99x"}], "extra": "4417"}
            )
            await self.bridge._handle_message(
                self.ws, {"type": "set_stays", "payload": [{**STAY_B, "checkin": "soon", "code": "31337"}]}
            )
            self.hass.services.async_call.side_effect = ha_fakes.HomeAssistantError("usercode 7051 rejected")
            await self.tick(DURING_B)
        visible = [r.getMessage() for r in logs.records if r.levelno >= logging.INFO]
        self.assertTrue(visible)
        for code in ("482913", "7051", "99x", "4417", "31337"):
            for line in visible:
                self.assertNotIn(code, line)


class KeypadLifecycleTests(KeypadTestCase):
    async def start(self, bridge: bridge_mod.SmartbnbBridge) -> None:
        with mock.patch.object(bridge_mod.SmartbnbBridge, "_run", new=mock.AsyncMock()):
            await bridge.async_start()
        self.bridge = bridge
        await self.settle()

    async def test_schedule_survives_a_restart_and_runs_without_the_cloud(self):
        self.now[0] = START
        await self.set_stays(STAY_A)
        self.assertEqual(self.keypad_events(), [])

        # Home Assistant restarts during the stay while the internet is down: no cloud, only storage.
        self.now[0] = DURING_A
        await self.start(self.make_bridge())
        self.assertEqual([e["code"] for e in self.keypad_events()], ["482913", "482913"])

        # Restarting again does not resend a code that is already on the lock.
        self.hass.bus.fired.clear()
        await self.start(self.make_bridge())
        self.assertEqual(self.keypad_events(), [])

        await self.bridge.async_stop()

    async def test_scheduler_checks_every_minute_until_stopped(self):
        await self.start(self.make_bridge())
        self.assertEqual(len(self.hass.time_intervals), 1)
        action, interval = self.hass.time_intervals[0]
        self.assertEqual(interval, timedelta(minutes=1))

        await self.set_stays(STAY_A)
        self.hass.bus.fired.clear()
        self.now[0] = DURING_A
        await action(DURING_A)
        self.assertEqual(len(self.keypad_events()), 2)

        await self.bridge.async_stop()
        self.assertEqual(self.hass.time_intervals, [])


class KeypadDevicesFlagTests(KeypadTestCase):
    async def devices_message(self, bridge: bridge_mod.SmartbnbBridge) -> dict[str, Any]:
        ws = FakeWebSocket()
        await bridge._handle_message(ws, {"type": "sync_devices"})
        protocol.validate_ha_message(ws.sent[0])
        return ws.sent[0]

    async def test_devices_says_when_keypad_codes_are_on(self):
        self.assertIs((await self.devices_message(self.make_bridge()))["keypad_codes"], True)
        for options in (
            {CONF_GUEST_ENTITIES: ["light.porch"]},
            {**KEYPAD_OPTIONS, CONF_ALLOW_LOCKS: False},
            {**KEYPAD_OPTIONS, CONF_KEYPAD_LOCKS: []},
        ):
            with self.subTest(options=options):
                self.assertFalse((await self.devices_message(self.make_bridge(options))).get("keypad_codes", False))

    async def test_keypad_locks_need_not_be_shared_with_guests(self):
        # Codes go on the lock even when guests can't lock or unlock it from the portal.
        message = await self.devices_message(self.make_bridge())
        self.assertEqual([d["entity_id"] for d in message["payload"]], ["light.porch"])
        self.assertIs(message["keypad_codes"], True)


if __name__ == "__main__":
    unittest.main()

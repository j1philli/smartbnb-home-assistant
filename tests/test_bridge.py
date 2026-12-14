"""SmartbnbBridge: guest command handling, device push and reconnect behaviour."""

from __future__ import annotations

import asyncio
import types
from datetime import datetime, timedelta, timezone
import unittest
from typing import Any
from unittest import mock

import ha_fakes
from ha_fakes import FakeClientSession, FakeWebSocket, HomeAssistant, RegistryEntry, WSMsgType

ha_fakes.load_integration()

from smartbnb import bridge as bridge_mod  # noqa: E402
from smartbnb import protocol  # noqa: E402
from smartbnb.const import (  # noqa: E402
    ALLOWED_DOMAINS,
    ALLOWED_SERVICES,
    CONF_ALLOW_LOCKS,
    CONF_BRIDGE_TOKEN,
    CONF_CLOUD_URL,
    CONF_GUEST_ENTITIES,
)

ENTRY_DATA = {CONF_CLOUD_URL: "https://api.smartbnb.app/", CONF_BRIDGE_TOKEN: "tok_123"}


def make_hass() -> HomeAssistant:
    hass = HomeAssistant()
    hass.states.set("light.living_room", "on", {"friendly_name": "Living room", "brightness": 180, "color_mode": "brightness"})
    hass.states.set("light.porch", "off", {"friendly_name": "Porch light"})
    hass.states.set("climate.main_floor", "cool", {
        "friendly_name": "Thermostat", "temperature": 70, "current_temperature": 72, "hvac_mode": "cool",
        "hvac_modes": ["off", "heat", "cool"], "min_temp": 62, "max_temp": 80, "preset_modes": ["away"],
    })
    hass.states.set("fan.bedroom", "on", {"friendly_name": "Ceiling fan", "percentage": 50})
    hass.states.set("cover.bedroom_blinds", "open", {"friendly_name": "Bedroom blinds", "current_position": 100})
    hass.states.set("cover.garage_door", "closed", {"friendly_name": "Garage door"})
    hass.states.set("scene.movie_night", "scening", {"friendly_name": "Movie night"})
    hass.states.set("switch.kettle", "off", {"friendly_name": "Kettle"})
    # Opt-in only: excluded by default unless the host enables allow_locks.
    hass.states.set("lock.front_door", "locked", {"friendly_name": "Front door", "code_format": "^\\d{4}$"})
    # Never shareable, whatever the allowlist or options say.
    hass.states.set("camera.porch", "idle", {"friendly_name": "Porch camera", "access_token": "secret"})
    hass.states.set("script.unlock_all", "off", {"friendly_name": "Unlock all"})
    hass.states.set("sensor.wifi_password", "pinecone-42", {"friendly_name": "Wi-Fi password"})
    return hass


def picked_everything(hass: HomeAssistant) -> list[str]:
    """The host picked every entity in Home Assistant (and one since removed), so these tests exercise the
    cloud whitelist and the domain/service rules on their own. Host-pick behaviour has its own tests."""
    return [state.entity_id for state in hass.states.async_all()] + ["light.removed_lamp"]


def make_bridge(hass: HomeAssistant, options: dict | None = None) -> bridge_mod.SmartbnbBridge:
    return bridge_mod.SmartbnbBridge(hass, ENTRY_DATA, {CONF_GUEST_ENTITIES: picked_everything(hass), **(options or {})})


def call(entity_id: str, action: str, data: dict | None = None, request_id: str = "req-1") -> dict:
    payload: dict[str, Any] = {"entity_id": entity_id, "action": action}
    if data is not None:
        payload["data"] = data
    return {"type": "call_service", "id": request_id, "payload": payload}


class BridgeTestCase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.hass = make_hass()
        self.bridge = make_bridge(self.hass)
        self.ws = FakeWebSocket()

    async def handle(self, message: Any) -> list[dict]:
        before = len(self.ws.sent)
        await self.bridge._handle_message(self.ws, message)
        return self.ws.sent[before:]

    async def share(self, *entity_ids: str) -> None:
        await self.handle({"type": "set_whitelist", "payload": list(entity_ids)})


class CommandHandlingTests(BridgeTestCase):
    async def test_late_unavailable_state_blocks_a_stale_command_until_recovery(self):
        await self.share("light.porch")
        self.hass.states.set("light.porch", "unavailable")
        result = await self.handle(call("light.porch", "turn_on"))
        self.assertEqual(result, [{"type": "error", "id": "req-1", "payload": "Device unavailable"}])
        self.hass.services.async_call.assert_not_awaited()
        self.hass.states.set("light.porch", "off")
        await self.handle(call("light.porch", "turn_on"))
        self.hass.services.async_call.assert_awaited_once()

    async def test_unknown_cover_can_still_accept_explicit_commands(self):
        await self.share("cover.bedroom_blinds")
        self.hass.states.set("cover.bedroom_blinds", "unknown")
        await self.handle(call("cover.bedroom_blinds", "open_cover"))
        self.hass.services.async_call.assert_awaited_once_with(
            "cover", "open_cover", {"entity_id": "cover.bedroom_blinds"}, blocking=True,
        )

    async def test_allowed_entity_calls_service_with_domain_service_and_data(self):
        await self.share("light.living_room")
        sent = await self.handle(call("light.living_room", "turn_on", {"brightness": 128}))

        self.hass.services.async_call.assert_awaited_once_with(
            "light", "turn_on", {"brightness": 128, "entity_id": "light.living_room"}, blocking=True
        )
        self.assertEqual(sent, [{"type": "response", "id": "req-1", "payload": {"success": True, "state": "on"}}])
        protocol.validate_ha_message(sent[0])

    async def test_response_reports_state_after_the_call(self):
        await self.share("light.porch")

        async def turn_on(domain, service, data, blocking):
            self.hass.states.set("light.porch", "on")

        self.hass.services.async_call.side_effect = turn_on
        sent = await self.handle(call("light.porch", "turn_on"))
        self.assertEqual(sent[0]["payload"], {"success": True, "state": "on"})

    async def test_call_without_data_sends_only_entity_id(self):
        await self.share("cover.bedroom_blinds")
        await self.handle(call("cover.bedroom_blinds", "close_cover"))
        self.hass.services.async_call.assert_awaited_once_with(
            "cover", "close_cover", {"entity_id": "cover.bedroom_blinds"}, blocking=True
        )

    async def test_every_allowed_domain_and_service_is_callable(self):
        entity_for = {
            "light": "light.living_room", "switch": "switch.kettle", "climate": "climate.main_floor",
            "cover": "cover.bedroom_blinds", "scene": "scene.movie_night", "fan": "fan.bedroom",
        }
        self.assertEqual(set(entity_for), ALLOWED_DOMAINS)
        await self.share(*entity_for.values())
        for domain, services in ALLOWED_SERVICES.items():
            for service in sorted(services):
                with self.subTest(f"{domain}.{service}"):
                    self.hass.services.async_call.reset_mock()
                    sent = await self.handle(call(entity_for[domain], service))
                    self.assertEqual(sent[0]["type"], "response", sent)
                    self.hass.services.async_call.assert_awaited_once()
                    self.assertEqual(self.hass.services.async_call.await_args.args[:2], (domain, service))

    async def test_entity_id_in_data_cannot_retarget_the_call(self):
        await self.share("light.living_room")
        for injected in ("lock.front_door", ["light.living_room", "light.porch"], "all", None):
            with self.subTest(injected=injected):
                self.hass.services.async_call.reset_mock()
                await self.handle(call("light.living_room", "turn_on", {"entity_id": injected, "brightness": 5}))
                domain, service, data = self.hass.services.async_call.await_args.args
                self.assertEqual((domain, service), ("light", "turn_on"))
                self.assertEqual(data, {"brightness": 5, "entity_id": "light.living_room"})
                # entity_id must be the last key so nothing merged after it could win.
                self.assertEqual(list(data)[-1], "entity_id")

    async def test_other_target_keys_in_data_cannot_widen_the_call(self):
        await self.share("light.living_room")
        for key, value in (("area_id", "garage"), ("device_id", "abc123"), ("floor_id", "upstairs"), ("label_id", "all_lights")):
            with self.subTest(key=key):
                self.hass.services.async_call.reset_mock()
                sent = await self.handle(call("light.living_room", "turn_on", {key: value, "brightness": 5}))
                if self.hass.services.async_call.await_count:
                    data = self.hass.services.async_call.await_args.args[2]
                    self.assertNotIn(key, data)
                else:
                    self.assertEqual(sent[0]["type"], "error")

    async def test_unshared_entity_is_rejected_without_calling_ha(self):
        await self.share("light.living_room")
        sent = await self.handle(call("cover.garage_door", "open_cover"))
        self.hass.services.async_call.assert_not_awaited()
        self.assertEqual(sent, [{"type": "error", "id": "req-1", "payload": "Entity not allowed"}])
        protocol.validate_ha_message(sent[0])

    async def test_unshared_and_missing_entities_get_the_same_error(self):
        # An unshared entity must not reveal whether it exists.
        await self.share("light.living_room")
        exists = await self.handle(call("cover.garage_door", "open_cover", request_id="a"))
        missing = await self.handle(call("cover.no_such_door", "open_cover", request_id="b"))
        self.assertEqual(exists[0]["payload"], missing[0]["payload"])

    async def test_shared_entity_missing_from_ha_is_rejected(self):
        await self.share("light.removed_lamp")
        sent = await self.handle(call("light.removed_lamp", "turn_on"))
        self.hass.services.async_call.assert_not_awaited()
        self.assertEqual(sent[0], {"type": "error", "id": "req-1", "payload": "Entity not found"})

    async def test_shared_entity_in_unsupported_domain_is_rejected(self):
        """With default options (allow_locks off), locks and always-unsupported domains are rejected."""
        self.assertFalse(self.bridge.allow_locks)
        await self.share("lock.front_door", "script.unlock_all", "camera.porch")
        for entity_id, action in (("lock.front_door", "unlock"), ("script.unlock_all", "turn_on"), ("camera.porch", "turn_on")):
            with self.subTest(entity_id):
                sent = await self.handle(call(entity_id, action))
                self.assertEqual(sent[0]["payload"], "Unsupported domain")
        self.hass.services.async_call.assert_not_awaited()

    async def test_unsupported_service_is_rejected(self):
        await self.share("light.living_room", "climate.main_floor", "scene.movie_night", "cover.garage_door")
        cases = [
            ("light.living_room", "reload"),
            ("light.living_room", "set_cover_position"),  # valid service, wrong domain
            ("climate.main_floor", "set_preset_mode"),
            ("scene.movie_night", "create"),
            ("scene.movie_night", "turn_off"),
            ("cover.garage_door", "toggle"),
            ("light.living_room", ""),
            ("light.living_room", "turn_on; rm -rf"),
        ]
        for entity_id, action in cases:
            with self.subTest(f"{entity_id} {action}"):
                sent = await self.handle(call(entity_id, action))
                self.assertEqual(sent[0]["payload"], "Unsupported action")
        self.hass.services.async_call.assert_not_awaited()

    async def test_service_failure_is_reported_as_error(self):
        await self.share("climate.main_floor")
        self.hass.services.async_call.side_effect = ha_fakes.HomeAssistantError("Temperature out of range")
        sent = await self.handle(call("climate.main_floor", "set_temperature", {"temperature": 99}))
        self.assertEqual(sent, [{"type": "error", "id": "req-1", "payload": "Temperature out of range"}])

    async def test_invalid_messages_are_ignored(self):
        await self.share("light.living_room")
        for message in (
            {"type": "call_service", "payload": {"entity_id": "light.living_room", "action": "turn_on"}},  # no id
            {"type": "call_service", "id": "x", "payload": {"entity_id": "light.living_room"}},
            {"type": "call_service", "id": "x", "payload": {"entity_id": "light.living_room", "action": "turn_on", "data": "x"}},
            {"type": "turn_everything_on"},
            {"payload": "nope"},
            [],
            "sync_devices",
            None,
        ):
            with self.subTest(message=message):
                self.assertEqual(await self.handle(message), [])
        self.hass.services.async_call.assert_not_awaited()

    async def test_invalid_set_whitelist_does_not_change_allowlist(self):
        await self.share("light.living_room")
        await self.handle({"type": "set_whitelist", "payload": "lock.front_door"})
        await self.handle({"type": "set_whitelist", "payload": ["lock.front_door", 1]})
        self.assertEqual(self.bridge.entity_whitelist, ["light.living_room"])

    async def test_set_whitelist_replaces_previous_allowlist(self):
        await self.share("light.living_room", "light.porch")
        await self.share("light.porch")
        sent = await self.handle(call("light.living_room", "turn_off"))
        self.assertEqual(sent[0]["payload"], "Entity not allowed")

    async def test_empty_allowlist_rejects_every_call(self):
        await self.share("light.living_room")
        await self.share()  # host unshared everything
        sent = await self.handle(call("cover.garage_door", "open_cover"))
        self.hass.services.async_call.assert_not_awaited()
        self.assertEqual(sent[0]["type"], "error")


class DevicePushTests(BridgeTestCase):
    async def test_sync_devices_pushes_a_valid_devices_message(self):
        sent = await self.handle({"type": "sync_devices"})
        self.assertEqual(len(sent), 1)
        self.assertEqual(sent[0]["type"], "devices")
        protocol.validate_ha_message(sent[0])

    async def test_push_never_includes_unsupported_domains(self):
        """With default options (allow_locks off), locks and always-unsupported domains are never pushed."""
        self.assertFalse(self.bridge.allow_locks)
        await self.share("lock.front_door", "camera.porch", "script.unlock_all", "sensor.wifi_password", "light.porch")
        for message in ({"type": "sync_devices"}, {"type": "set_whitelist", "payload": []}):
            with self.subTest(message["type"]):
                sent = await self.handle(message)
                domains = {device["domain"] for device in sent[0]["payload"]}
                self.assertTrue(domains <= ALLOWED_DOMAINS, domains)

    async def test_push_contains_every_allowlisted_shareable_entity(self):
        """With default options (allow_locks off), allowlisted locks are still omitted from device pushes."""
        shared = ["light.living_room", "climate.main_floor", "cover.bedroom_blinds"]
        sent = await self.handle({"type": "set_whitelist", "payload": shared + ["lock.front_door"]})
        self.assertEqual(self.bridge.entity_whitelist, shared + ["lock.front_door"])
        pushed = {device["entity_id"] for device in sent[0]["payload"]}
        self.assertTrue(set(shared) <= pushed, pushed)
        self.assertNotIn("lock.front_door", pushed)

    async def test_set_whitelist_pushes_devices_again(self):
        sent = await self.handle({"type": "set_whitelist", "payload": ["light.porch"]})
        self.assertEqual([m["type"] for m in sent], ["devices"])

    async def test_empty_allowlist_pushes_every_shareable_device_for_the_host_editor(self):
        sent = await self.handle({"type": "set_whitelist", "payload": []})
        pushed = [device["entity_id"] for device in sent[0]["payload"]]
        self.assertEqual(sorted(pushed), sorted([
            "light.living_room", "light.porch", "climate.main_floor", "fan.bedroom", "cover.bedroom_blinds",
            "cover.garage_door", "scene.movie_night", "switch.kettle",
        ]))

    async def test_push_keeps_unshared_shareable_devices_for_the_host_editor(self):
        sent = await self.handle({"type": "set_whitelist", "payload": ["light.living_room"]})
        pushed = {device["entity_id"] for device in sent[0]["payload"]}
        self.assertIn("light.porch", pushed)
        self.assertIn("cover.garage_door", pushed)

    async def test_only_safe_attributes_are_pushed(self):
        sent = await self.handle({"type": "sync_devices"})
        by_id = {device["entity_id"]: device for device in sent[0]["payload"]}
        self.assertEqual(by_id["light.living_room"]["attributes"], {"brightness": 180})
        self.assertEqual(by_id["climate.main_floor"]["attributes"], {
            "temperature": 70, "current_temperature": 72, "hvac_mode": "cool",
            "hvac_modes": ["off", "heat", "cool"], "min_temp": 62, "max_temp": 80,
        })
        self.assertEqual(by_id["fan.bedroom"]["attributes"], {"percentage": 50})
        self.assertEqual(by_id["cover.bedroom_blinds"]["attributes"], {"current_position": 100})
        for device in by_id.values():
            self.assertNotIn("friendly_name", device["attributes"])

    async def test_device_fields_and_sorting(self):
        self.hass.entity_registry.entities["fan.bedroom"] = RegistryEntry("fan.bedroom", name="A bedroom fan (renamed)")
        self.hass.states.set("switch.unnamed", "on", {})
        self.bridge = make_bridge(self.hass)  # the host picks the new switch too
        sent = await self.handle({"type": "sync_devices"})
        devices = sent[0]["payload"]
        names = [device["friendly_name"] for device in devices]
        self.assertEqual(names, sorted(names))
        by_id = {device["entity_id"]: device for device in devices}
        self.assertEqual(by_id["fan.bedroom"]["friendly_name"], "A bedroom fan (renamed)")
        self.assertEqual(by_id["switch.unnamed"]["friendly_name"], "switch.unnamed")
        self.assertEqual(by_id["light.porch"], {
            "entity_id": "light.porch", "friendly_name": "Porch light", "domain": "light", "state": "off", "attributes": {},
        })


class LockOptInTests(BridgeTestCase):
    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        self.hass.states.set("lock.back_door", "unlocked", {"friendly_name": "Back door", "changed_by": "host"})
        self.bridge = make_bridge(self.hass, {CONF_ALLOW_LOCKS: True})

    async def test_allow_locks_false_behaves_like_default(self):
        self.bridge = make_bridge(self.hass, {CONF_ALLOW_LOCKS: False})
        self.assertFalse(self.bridge.allow_locks)

        sent_devices = await self.handle({"type": "set_whitelist", "payload": ["lock.front_door", "light.living_room"]})
        pushed = {device["entity_id"] for device in sent_devices[0]["payload"]}
        self.assertNotIn("lock.front_door", pushed)
        self.assertNotIn("lock.back_door", pushed)
        self.assertIn("light.living_room", pushed)

        for action in ("lock", "unlock"):
            with self.subTest(action=action):
                sent = await self.handle(call("lock.front_door", action))
                self.assertEqual(sent, [{"type": "error", "id": "req-1", "payload": "Unsupported domain"}])
        self.hass.services.async_call.assert_not_awaited()

    async def test_non_boolean_allow_locks_fails_closed(self):
        self.bridge = make_bridge(self.hass, {CONF_ALLOW_LOCKS: "false"})
        self.assertFalse(self.bridge.allow_locks)
        await self.share("lock.front_door")
        sent = await self.handle(call("lock.front_door", "unlock"))
        self.assertEqual(sent[0]["payload"], "Unsupported domain")
        self.hass.services.async_call.assert_not_awaited()

    async def test_opt_in_reports_locks_across_all_lock_states_without_sensitive_attributes(self):
        self.hass.states.set("lock.jammed_door", "jammed", {"friendly_name": "Jammed door"})
        self.hass.states.set("lock.locking_door", "locking", {"friendly_name": "Locking door"})
        self.hass.states.set("lock.unlocking_door", "unlocking", {"friendly_name": "Unlocking door"})
        self.hass.entity_registry.entities["lock.back_door"] = RegistryEntry("lock.back_door", name="Patio lock")
        self.bridge = make_bridge(self.hass, {CONF_ALLOW_LOCKS: True})  # the host picks the new locks too

        sent = await self.handle({"type": "sync_devices"})
        protocol.validate_ha_message(sent[0])
        by_id = {device["entity_id"]: device for device in sent[0]["payload"]}

        self.assertEqual(by_id["lock.front_door"], {
            "entity_id": "lock.front_door",
            "friendly_name": "Front door",
            "domain": "lock",
            "state": "locked",
            "attributes": {},
        })
        self.assertEqual(by_id["lock.back_door"], {
            "entity_id": "lock.back_door",
            "friendly_name": "Patio lock",
            "domain": "lock",
            "state": "unlocked",
            "attributes": {},
        })
        self.assertEqual(by_id["lock.jammed_door"]["state"], "jammed")
        self.assertEqual(by_id["lock.locking_door"]["state"], "locking")
        self.assertEqual(by_id["lock.unlocking_door"]["state"], "unlocking")

    async def test_opt_in_allows_lock_and_unlock_for_allowlisted_lock(self):
        await self.share("lock.front_door")

        async def apply_lock_service(domain, service, data, blocking):
            self.hass.states.set(data["entity_id"], "unlocked" if service == "unlock" else "locked")

        self.hass.services.async_call.side_effect = apply_lock_service

        for action, expected_state in (("unlock", "unlocked"), ("lock", "locked")):
            with self.subTest(action=action):
                self.hass.services.async_call.reset_mock()
                sent = await self.handle(call("lock.front_door", action))
                self.hass.services.async_call.assert_awaited_once_with(
                    "lock", action, {"entity_id": "lock.front_door"}, blocking=True
                )
                self.assertEqual(
                    sent,
                    [{"type": "response", "id": "req-1", "payload": {"success": True, "state": expected_state}}],
                )
                protocol.validate_ha_message(sent[0])

    async def test_opt_in_rejects_non_allowlisted_lock(self):
        # Empty allowlist fails closed.
        sent = await self.handle(call("lock.front_door", "unlock"))
        self.assertEqual(sent, [{"type": "error", "id": "req-1", "payload": "Entity not allowed"}])

        # Allowlisting one lock does not permit another lock.
        await self.share("lock.front_door")
        sent = await self.handle(call("lock.back_door", "unlock"))
        self.assertEqual(sent, [{"type": "error", "id": "req-1", "payload": "Entity not allowed"}])
        self.hass.services.async_call.assert_not_awaited()

    async def test_opt_in_rejects_other_lock_services_such_as_open(self):
        await self.share("lock.front_door")
        for action in ("open", "turn_on", "turn_off", "toggle"):
            with self.subTest(action=action):
                sent = await self.handle(call("lock.front_door", action))
                self.assertEqual(sent, [{"type": "error", "id": "req-1", "payload": "Unsupported action"}])
        self.hass.services.async_call.assert_not_awaited()

    async def test_opt_in_drops_all_service_data_including_code(self):
        await self.share("lock.front_door")
        for action in ("unlock", "lock"):
            with self.subTest(action=action):
                self.hass.services.async_call.reset_mock()
                sent = await self.handle(
                    call(
                        "lock.front_door",
                        action,
                        {"code": "1234", "entity_id": "lock.back_door", "area_id": "entry", "extra": "nope"},
                    )
                )
                self.assertEqual(sent[0]["type"], "response")
                self.hass.services.async_call.assert_awaited_once_with(
                    "lock", action, {"entity_id": "lock.front_door"}, blocking=True
                )

    async def test_opt_in_still_never_bridges_cameras_scripts_or_sensors(self):
        await self.share("lock.front_door", "camera.porch", "script.unlock_all", "sensor.wifi_password")
        sent = await self.handle({"type": "sync_devices"})
        pushed = {device["entity_id"] for device in sent[0]["payload"]}
        self.assertIn("lock.front_door", pushed)
        self.assertNotIn("camera.porch", pushed)
        self.assertNotIn("script.unlock_all", pushed)
        self.assertNotIn("sensor.wifi_password", pushed)

        for entity_id, action in (
            ("camera.porch", "turn_on"),
            ("script.unlock_all", "turn_on"),
            ("sensor.wifi_password", "turn_on"),
        ):
            with self.subTest(entity_id=entity_id):
                res = await self.handle(call(entity_id, action))
                self.assertEqual(res[0]["payload"], "Unsupported domain")
        self.hass.services.async_call.assert_not_awaited()


class _AsyncioProxy(types.SimpleNamespace):
    """asyncio as seen by bridge.py, with wait_for shortened and recorded."""

    def __init__(self, delays: list[float]) -> None:
        super().__init__()
        self._delays = delays

    def __getattr__(self, name: str) -> Any:
        return getattr(asyncio, name)

    async def wait_for(self, aw, timeout=None):
        self._delays.append(timeout)
        return await asyncio.wait_for(aw, timeout=0.01 if timeout else timeout)


class ConnectionTestCase(unittest.IsolatedAsyncioTestCase):
    """Runs the real connection loop against scripted FakeWebSockets, with fast retries and a fake clock."""

    async def asyncSetUp(self) -> None:
        self.hass = make_hass()
        self.delays: list[float] = []
        self.connects: list[dict] = []
        self.outcomes: list[Any] = []
        self.clock = [0.0]
        FakeClientSession.instances = []
        patches = [
            mock.patch.object(bridge_mod, "asyncio", _AsyncioProxy(self.delays)),
            # Jitter always lands on the top of its range, so delays are exact and a test sees the worst case.
            mock.patch.object(bridge_mod, "random", types.SimpleNamespace(uniform=lambda low, high: high)),
            mock.patch.object(bridge_mod, "time", types.SimpleNamespace(monotonic=lambda: self.clock[0])),
            mock.patch.object(
                bridge_mod.aiohttp, "ClientSession", lambda *a, **k: FakeClientSession(self.outcomes, self.connects)
            ),
        ]
        for patch in patches:
            patch.start()
            self.addCleanup(patch.stop)
        self.bridge = make_bridge(self.hass)

    async def asyncTearDown(self) -> None:
        task = self.bridge._task
        if task and not task.done():
            task.cancel()
            try:
                await task
            except BaseException:
                pass

    async def wait_until(self, predicate, timeout: float = 2.0) -> None:
        async def _poll():
            while not predicate():
                await asyncio.sleep(0.005)

        await asyncio.wait_for(_poll(), timeout)


class ReconnectTests(ConnectionTestCase):
    async def test_connect_url_uses_wss_token_and_heartbeat(self):
        ws = FakeWebSocket()
        self.outcomes.append(ws)
        await self.bridge.async_start()
        await ws.wait_for_sent(1)
        self.assertEqual(self.connects[0]["url"], "wss://api.smartbnb.app/api/bridge/ws?token=tok_123&protocol=1")
        self.assertEqual(self.connects[0]["heartbeat"], 30)

    async def test_plain_http_cloud_url_uses_ws(self):
        bridge = bridge_mod.SmartbnbBridge(self.hass, {CONF_CLOUD_URL: "http://localhost:8787", CONF_BRIDGE_TOKEN: "t"})
        ws = FakeWebSocket()
        self.outcomes.append(ws)
        await bridge.async_start()
        await ws.wait_for_sent(1)
        self.assertEqual(self.connects[0]["url"], "ws://localhost:8787/api/bridge/ws?token=t&protocol=1")
        bridge._task.cancel()

    async def test_pushes_devices_as_soon_as_connected(self):
        ws = FakeWebSocket()
        self.outcomes.append(ws)
        await self.bridge.async_start()
        sent = await ws.wait_for_sent(1)
        self.assertEqual(sent[0]["type"], "devices")

    async def test_retries_after_failures_back_off_exponentially(self):
        ws = FakeWebSocket()
        self.outcomes.extend(
            [ha_fakes.ClientConnectionError("refused"), ha_fakes.ClientResponseError(502), TimeoutError(), ws]
        )
        await self.bridge.async_start()
        await ws.wait_for_sent(1)
        self.assertEqual(len(self.connects), 4)
        self.assertEqual(self.delays, [2.0, 4.0, 8.0])
        # Every attempt's session is closed, including failed ones.
        self.assertTrue(all(session.closed for session in FakeClientSession.instances[:3]))

    async def test_reconnects_when_the_server_closes_the_socket(self):
        first, second = FakeWebSocket(), FakeWebSocket()
        self.outcomes.extend([first, second])
        await self.bridge.async_start()
        await first.wait_for_sent(1)
        first.close_from_server()
        await second.wait_for_sent(1)
        self.assertEqual(len(self.connects), 2)
        self.assertEqual(self.delays, [2.0])
        self.assertTrue(FakeClientSession.instances[0].closed)

    async def test_cloud_restart_reconnects_within_three_seconds(self):
        for code in (1012, 1001):
            with self.subTest(close_code=code):
                self.delays.clear()
                first, second = FakeWebSocket(), FakeWebSocket()
                self.outcomes.extend([first, second])
                bridge = bridge_mod.SmartbnbBridge(self.hass, ENTRY_DATA)
                await bridge.async_start()
                await first.wait_for_sent(1)
                first.close_from_server(code)
                await second.wait_for_sent(1)
                self.assertEqual(self.delays, [bridge_mod.RESTART_RECONNECT_SECONDS[1]])
                self.assertLessEqual(self.delays[0], 3.0)
                await bridge.async_stop()

    async def test_a_long_lived_connection_resets_the_backoff(self):
        first, second = FakeWebSocket(), FakeWebSocket()
        self.outcomes.extend([ha_fakes.ClientConnectionError("down"), ha_fakes.ClientConnectionError("down"), first, second])
        await self.bridge.async_start()
        await first.wait_for_sent(1)
        self.clock[0] += bridge_mod.STABLE_CONNECTION_SECONDS
        first.close_from_server()
        await second.wait_for_sent(1)
        # Two failures (2 s, 4 s), then a healthy connection: the next drop starts again at 2 s, not 8 s.
        self.assertEqual(self.delays, [2.0, 4.0, 2.0])

    async def test_a_connection_that_drops_at_once_keeps_backing_off(self):
        # E.g. the cloud accepts the socket and closes it with 1008 because the bridge token was revoked.
        first, second = FakeWebSocket(), FakeWebSocket()
        self.outcomes.extend([ha_fakes.ClientConnectionError("down"), first, second])
        await self.bridge.async_start()
        await first.wait_for_sent(1)
        first.close_from_server(1008)
        await second.wait_for_sent(1)
        self.assertEqual(self.delays, [2.0, 4.0])

    async def test_an_outage_logs_one_warning_and_no_stack_trace(self):
        ws = FakeWebSocket()
        self.outcomes.extend([ha_fakes.ClientConnectionError("refused")] * 4 + [ws])
        with self.assertLogs(bridge_mod._LOGGER, level="DEBUG") as logs:
            await self.bridge.async_start()
            await ws.wait_for_sent(1)
        warnings = [record for record in logs.records if record.levelname == "WARNING"]
        self.assertEqual(len(warnings), 1)
        self.assertIn("unreachable", warnings[0].getMessage())
        self.assertTrue(all(record.exc_info is None for record in logs.records))

    async def test_unexpected_errors_still_log_a_stack_trace(self):
        ws = FakeWebSocket()
        self.outcomes.extend([RuntimeError("boom"), ws])
        with self.assertLogs(bridge_mod._LOGGER, level="ERROR") as logs:
            await self.bridge.async_start()
            await ws.wait_for_sent(1)
        self.assertIsNotNone(logs.records[0].exc_info)


    async def test_stop_during_backoff_ends_the_loop(self):
        # Every connect fails, so the loop is parked in its retry wait.
        await self.bridge.async_start()
        await self.wait_until(lambda: len(self.connects) >= 1)
        await asyncio.wait_for(self.bridge.async_stop(), 1)
        attempts = len(self.connects)
        await asyncio.sleep(0.05)
        self.assertEqual(len(self.connects), attempts)
        self.assertIsNone(self.bridge._task)

    async def test_start_twice_runs_one_connection_loop(self):
        ws = FakeWebSocket()
        self.outcomes.append(ws)
        await self.bridge.async_start()
        first_task = self.bridge._task
        await self.bridge.async_start()
        self.assertIs(self.bridge._task, first_task)

    async def test_non_text_frames_are_ignored(self):
        ws = FakeWebSocket()
        self.outcomes.append(ws)
        await self.bridge.async_start()
        await ws.wait_for_sent(1)
        ws.push_frame(WSMsgType.BINARY, b'{"type":"sync_devices"}')
        ws.push_frame(WSMsgType.PING, b"")
        ws.push({"type": "sync_devices"})
        await ws.wait_for_sent(2)
        await asyncio.sleep(0.02)
        self.assertEqual([m["type"] for m in ws.sent], ["devices", "devices"])
        self.assertEqual(len(self.connects), 1)

    async def test_commands_over_the_socket_are_answered(self):
        ws = FakeWebSocket()
        self.outcomes.append(ws)
        await self.bridge.async_start()
        await ws.wait_for_sent(1)
        ws.push({"type": "set_whitelist", "payload": ["light.living_room"]})
        ws.push(call("light.living_room", "toggle", request_id="r-9"))
        sent = await ws.wait_for_sent(3)
        self.assertEqual(sent[2], {"type": "response", "id": "r-9", "payload": {"success": True, "state": "on"}})

    async def test_malformed_json_frame_does_not_drop_the_connection(self):
        ws = FakeWebSocket()
        self.outcomes.append(ws)
        await self.bridge.async_start()
        await ws.wait_for_sent(1)
        ws.push_text("{not json")
        ws.push({"type": "sync_devices"})
        await ws.wait_for_sent(2)
        self.assertEqual(len(self.connects), 1)

    async def test_stop_while_connected_returns_promptly(self):
        ws = FakeWebSocket()
        self.outcomes.append(ws)
        await self.bridge.async_start()
        await ws.wait_for_sent(1)
        await asyncio.wait_for(self.bridge.async_stop(), 1)
        self.assertTrue(ws.closed)


class HostPickTests(BridgeTestCase):
    """The host picks shared devices in Home Assistant; the cloud can only narrow that list."""

    def bridge_with(self, picked: list[str], **options: Any) -> bridge_mod.SmartbnbBridge:
        return bridge_mod.SmartbnbBridge(self.hass, ENTRY_DATA, {CONF_GUEST_ENTITIES: picked, **options})

    async def test_devices_lists_only_what_the_host_picked(self):
        self.bridge = self.bridge_with(["light.porch", "climate.main_floor"])
        sent = await self.handle({"type": "sync_devices"})
        self.assertEqual(sorted(d["entity_id"] for d in sent[0]["payload"]), ["climate.main_floor", "light.porch"])
        protocol.validate_ha_message(sent[0])

    async def test_nothing_picked_shares_nothing(self):
        self.bridge = bridge_mod.SmartbnbBridge(self.hass, ENTRY_DATA)
        sent = await self.handle({"type": "set_whitelist", "payload": ["light.porch", "switch.kettle"]})
        self.assertEqual(sent[0]["payload"], [])
        reply = await self.handle(call("light.porch", "turn_on"))
        self.assertEqual(reply, [{"type": "error", "id": "req-1", "payload": "Entity not allowed"}])
        self.hass.services.async_call.assert_not_awaited()

    async def test_command_needs_both_the_host_pick_and_the_cloud_whitelist(self):
        self.bridge = self.bridge_with(["light.porch", "switch.kettle"])
        await self.share("light.porch", "cover.garage_door")
        # Picked but not whitelisted, and whitelisted but not picked (a compromised cloud asking for more).
        for entity_id, action in (("switch.kettle", "turn_on"), ("cover.garage_door", "open_cover")):
            with self.subTest(entity_id):
                reply = await self.handle(call(entity_id, action))
                self.assertEqual(reply[0]["payload"], "Entity not allowed")
        self.hass.services.async_call.assert_not_awaited()
        reply = await self.handle(call("light.porch", "turn_on"))
        self.assertEqual(reply[0]["type"], "response")
        self.hass.services.async_call.assert_awaited_once()

    async def test_turning_locks_off_drops_picked_locks(self):
        picked = ["lock.front_door", "light.porch"]
        self.bridge = self.bridge_with(picked, **{CONF_ALLOW_LOCKS: True})
        sent = await self.handle({"type": "sync_devices"})
        self.assertEqual(sorted(d["entity_id"] for d in sent[0]["payload"]), ["light.porch", "lock.front_door"])

        self.bridge = self.bridge_with(picked, **{CONF_ALLOW_LOCKS: False})
        await self.share("lock.front_door", "light.porch")
        sent = await self.handle({"type": "sync_devices"})
        self.assertEqual([d["entity_id"] for d in sent[0]["payload"]], ["light.porch"])
        self.assertEqual(self.bridge.guest_entities, ["light.porch"])
        reply = await self.handle(call("lock.front_door", "unlock"))
        self.assertEqual(reply[0]["type"], "error")
        self.hass.services.async_call.assert_not_awaited()

    async def test_picked_entities_outside_shareable_domains_are_never_reported(self):
        # Options are host-editable storage; a hand-edited camera or script must still be ignored.
        self.bridge = self.bridge_with(["camera.porch", "script.unlock_all", "sensor.wifi_password", "light.porch"])
        await self.share("camera.porch", "light.porch")
        sent = await self.handle({"type": "sync_devices"})
        self.assertEqual([d["entity_id"] for d in sent[0]["payload"]], ["light.porch"])
        reply = await self.handle(call("camera.porch", "turn_on"))
        self.assertEqual(reply[0]["type"], "error")
        self.hass.services.async_call.assert_not_awaited()


def expiring_call(entity_id: str, action: str, expires_at: Any, request_id: str = "req-1") -> dict:
    message = call(entity_id, action, request_id=request_id)
    message["payload"]["expires_at"] = expires_at
    return message


class CommandExpiryTests(BridgeTestCase):
    NOW = datetime(2026, 12, 5, 18, 0, 0, tzinfo=timezone.utc)

    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        patch = mock.patch.object(bridge_mod, "utcnow", lambda: self.NOW)
        patch.start()
        self.addCleanup(patch.stop)
        await self.share("lock.front_door", "light.porch")

    def at(self, seconds: float) -> str:
        return (self.NOW + timedelta(seconds=seconds)).isoformat().replace("+00:00", "Z")

    async def test_expired_command_is_refused_without_calling_ha(self):
        reply = await self.handle(expiring_call("light.porch", "turn_on", self.at(-10)))
        self.assertEqual(reply, [{"type": "error", "id": "req-1", "payload": "Command expired"}])
        protocol.validate_ha_message(reply[0])
        self.hass.services.async_call.assert_not_awaited()

    async def test_unexpired_command_runs(self):
        for expires_at in (self.at(30), "2026-12-05T13:00:30-05:00"):
            with self.subTest(expires_at=expires_at):
                self.hass.services.async_call.reset_mock()
                reply = await self.handle(expiring_call("light.porch", "turn_on", expires_at))
                self.assertEqual(reply[0]["type"], "response")
                self.hass.services.async_call.assert_awaited_once()
        # ...and the same command a little late does not.
        self.hass.services.async_call.reset_mock()
        reply = await self.handle(expiring_call("light.porch", "turn_on", self.at(-30)))
        self.assertEqual(reply[0]["payload"], "Command expired")
        self.hass.services.async_call.assert_not_awaited()

    async def test_two_seconds_of_clock_skew_is_tolerated(self):
        reply = await self.handle(expiring_call("light.porch", "turn_on", self.at(-1.5)))
        self.assertEqual(reply[0]["type"], "response")
        reply = await self.handle(expiring_call("light.porch", "turn_on", self.at(-2.5), request_id="req-2"))
        self.assertEqual(reply, [{"type": "error", "id": "req-2", "payload": "Command expired"}])
        self.assertEqual(self.hass.services.async_call.await_count, 1)

    async def test_malformed_expiry_is_rejected(self):
        for expires_at in ("soon", "", "2026-13-45T00:00:00Z", "2026-12-05T18:00:30"):  # last: no UTC offset
            with self.subTest(expires_at=expires_at):
                reply = await self.handle(expiring_call("light.porch", "turn_on", expires_at))
                self.assertEqual(reply, [{"type": "error", "id": "req-1", "payload": "Invalid command expiry"}])
        self.hass.services.async_call.assert_not_awaited()

    async def test_late_unlock_is_refused(self):
        self.bridge = make_bridge(self.hass, {CONF_ALLOW_LOCKS: True})
        await self.share("lock.front_door")
        reply = await self.handle(expiring_call("lock.front_door", "unlock", self.at(-60)))
        self.assertEqual(reply[0]["payload"], "Command expired")
        self.hass.services.async_call.assert_not_awaited()


class StatePushTests(ConnectionTestCase):
    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        patch = mock.patch.object(bridge_mod, "STATE_PUSH_DEBOUNCE_SECONDS", 0.05)
        patch.start()
        self.addCleanup(patch.stop)
        self.bridge = bridge_mod.SmartbnbBridge(
            self.hass, ENTRY_DATA, {CONF_GUEST_ENTITIES: ["light.porch", "climate.main_floor"]}
        )

    async def connect(self) -> FakeWebSocket:
        ws = FakeWebSocket()
        self.outcomes.append(ws)
        await self.bridge.async_start()
        await ws.wait_for_sent(1)
        return ws

    async def test_connect_and_reconnect_each_report_once_then_answer_explicit_sync(self):
        first = await self.connect()
        second = FakeWebSocket()
        self.outcomes.append(second)
        await asyncio.sleep(0.12)
        self.assertEqual(len(first.sent), 1)
        first.close_from_server()
        await second.wait_for_sent(1)
        await asyncio.sleep(0.12)
        self.assertEqual(len(second.sent), 1)
        second.push({"type": "sync_devices"})
        await second.wait_for_sent(2)
        self.assertEqual(first.sent[0], second.sent[1])

    async def test_fallback_report_if_the_server_does_not_send_its_initial_whitelist(self):
        ws = FakeWebSocket(initial_whitelist=False)
        self.outcomes.append(ws)
        await self.bridge.async_start()
        await ws.wait_for_sent(1)
        self.assertEqual(ws.sent[0]["type"], "devices")
        self.assertEqual(self.bridge.entity_whitelist, [])

    async def test_live_device_unavailability_and_recovery_are_forwarded(self):
        ws = await self.connect()
        for count, state in enumerate(("unavailable", "off"), start=2):
            self.hass.states.set("light.porch", state, {"friendly_name": "Porch light"})
            await ws.wait_for_sent(count)
            devices = {d["entity_id"]: d for d in ws.sent[-1]["payload"]}
            self.assertEqual(devices["light.porch"]["state"], state)
            self.assertEqual(devices["climate.main_floor"]["state"], "cool")
        self.assertEqual(len(self.connects), 1)

    async def test_a_burst_of_state_changes_becomes_one_devices_message(self):
        ws = await self.connect()
        self.hass.states.set("light.porch", "on", {"friendly_name": "Porch light", "brightness": 10})
        self.hass.states.set("light.porch", "on", {"friendly_name": "Porch light", "brightness": 90})
        self.hass.states.set("climate.main_floor", "heat", {"friendly_name": "Thermostat"})
        await ws.wait_for_sent(2)
        await asyncio.sleep(0.15)
        self.assertEqual([m["type"] for m in ws.sent], ["devices", "devices"])
        by_id = {d["entity_id"]: d for d in ws.sent[1]["payload"]}
        self.assertEqual(by_id["light.porch"]["attributes"], {"brightness": 90})
        self.assertEqual(by_id["climate.main_floor"]["state"], "heat")
        protocol.validate_ha_message(ws.sent[1])

    async def test_changes_to_unshared_entities_are_not_pushed(self):
        ws = await self.connect()
        self.assertTrue(self.hass.states.listeners)
        self.hass.states.set("switch.kettle", "on", {"friendly_name": "Kettle"})
        self.hass.states.set("lock.front_door", "unlocked", {"friendly_name": "Front door"})
        await asyncio.sleep(0.15)
        self.assertEqual(len(ws.sent), 1)

    async def test_nothing_is_sent_while_disconnected_and_listeners_do_not_pile_up(self):
        first, second = FakeWebSocket(), FakeWebSocket()
        self.outcomes.append(first)
        await self.bridge.async_start()
        await first.wait_for_sent(1)
        self.assertEqual(len(self.hass.states.listeners), 1)
        first.close_from_server()
        await self.wait_until(lambda: not self.hass.states.listeners)
        self.hass.states.set("light.porch", "on", {"friendly_name": "Porch light"})
        await asyncio.sleep(0.15)
        self.assertEqual(len(first.sent), 1)

        self.outcomes.append(second)
        await second.wait_for_sent(1)
        self.assertEqual(len(self.hass.states.listeners), 1)
        self.hass.states.set("light.porch", "off", {"friendly_name": "Porch light"})
        await second.wait_for_sent(2)
        self.assertEqual(len(first.sent), 1)

    async def test_pending_push_is_cancelled_on_disconnect(self):
        ws = await self.connect()
        self.hass.states.set("light.porch", "on", {"friendly_name": "Porch light"})
        await ws.wait_for_sent(2)
        # A change still waiting out the debounce when the bridge stops is dropped, not sent late.
        self.hass.states.set("light.porch", "off", {"friendly_name": "Porch light"})
        await self.bridge.async_stop()
        await asyncio.sleep(0.15)
        self.assertEqual(len(ws.sent), 2)
        self.assertEqual(self.hass.states.listeners, [])


class UnreachableNotificationTests(ConnectionTestCase):
    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        self.bridge = bridge_mod.SmartbnbBridge(self.hass, ENTRY_DATA, {}, entry_id="entry-7")
        self.notification_id = "smartbnb_cloud_unreachable_entry-7"

    async def test_host_is_told_after_ten_minutes_and_it_clears_on_reconnect(self):
        await self.bridge.async_start()  # nothing scripted: every attempt fails
        await self.wait_until(lambda: len(self.connects) >= 3)
        self.clock[0] += 599
        attempts = len(self.connects)
        await self.wait_until(lambda: len(self.connects) >= attempts + 2)
        self.assertEqual(self.hass.notifications, {})

        self.clock[0] += 2
        await self.wait_until(lambda: self.notification_id in self.hass.notifications)
        self.assertIn("SmartBNB", self.hass.notifications[self.notification_id]["title"])

        ws = FakeWebSocket()
        self.outcomes.append(ws)
        await ws.wait_for_sent(1)
        self.assertEqual(self.hass.notifications, {})

    async def test_outage_clock_starts_when_a_working_connection_drops(self):
        ws = FakeWebSocket()
        self.outcomes.append(ws)
        await self.bridge.async_start()
        await ws.wait_for_sent(1)
        self.clock[0] += 3600  # a long healthy connection does not count as an outage
        ws.close_from_server(1006)
        await self.wait_until(lambda: len(self.connects) >= 3)
        self.assertEqual(self.hass.notifications, {})
        self.clock[0] += 601
        await self.wait_until(lambda: self.notification_id in self.hass.notifications)
        await self.bridge.async_stop()
        self.assertEqual(self.hass.notifications, {})


class RetryDelayTests(unittest.TestCase):
    def test_grows_exponentially_with_jitter_and_caps_at_a_minute(self):
        for failures in range(12):
            ceiling = min(bridge_mod.RECONNECT_MAX_SECONDS, bridge_mod.RECONNECT_BASE_SECONDS * 2**failures)
            for _ in range(200):
                delay = bridge_mod.retry_delay(failures)
                self.assertGreaterEqual(delay, ceiling / 2)
                self.assertLessEqual(delay, ceiling)
        self.assertLessEqual(bridge_mod.retry_delay(50), 60.0)

    def test_retries_are_spread_out_rather_than_simultaneous(self):
        delays = {round(bridge_mod.retry_delay(3), 3) for _ in range(100)}
        self.assertGreater(len(delays), 50)


if __name__ == "__main__":
    unittest.main()

"""Config flow: pairing with a code from the host dashboard."""

from __future__ import annotations

import asyncio
import unittest
from typing import Any

import ha_fakes
from ha_fakes import ConfigEntry, HomeAssistant, run_flow_step

ha_fakes.load_integration()

from smartbnb import config_flow  # noqa: E402
from smartbnb.const import (  # noqa: E402
    CONF_ALLOW_LOCKS,
    CONF_BRIDGE_TOKEN,
    CONF_CLOUD_URL,
    CONF_GUEST_ENTITIES,
    CONF_KEYPAD_LOCKS,
    CONF_KEYPAD_SLOT,
    CONF_LISTING_ID,
    CONF_LISTING_NAME,
    CONF_REPORT_ERRORS,
    DEFAULT_CLOUD_URL,
    DOMAIN,
)


class FakeResponse:
    def __init__(self, status: int, body: Any = None) -> None:
        self.status = status
        self._body = body

    async def __aenter__(self) -> "FakeResponse":
        return self

    async def __aexit__(self, *exc: Any) -> None:
        return None

    def raise_for_status(self) -> None:
        if self.status >= 400:
            raise ha_fakes.ClientResponseError(self.status, "error")

    async def json(self) -> Any:
        if isinstance(self._body, Exception):
            raise self._body
        return self._body


class FakeHttpSession:
    """Scripted responses per (method, path); records every request."""

    def __init__(self, routes: dict[tuple[str, str], Any]) -> None:
        self.routes = routes
        self.requests: list[dict[str, Any]] = []

    def _request(self, method: str, url: str, **kwargs: Any) -> FakeResponse:
        self.requests.append({"method": method, "url": url, **kwargs})
        path = url.split("://", 1)[1].split("/", 1)[1]
        outcome = self.routes[(method, "/" + path)]
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome

    def post(self, url: str, **kwargs: Any) -> FakeResponse:
        return self._request("POST", url, **kwargs)

    def get(self, url: str, **kwargs: Any) -> FakeResponse:
        return self._request("GET", url, **kwargs)


PAIR_OK = FakeResponse(200, {"listingId": "lst_1", "bridgeToken": "brg_secret"})
CONFIG_OK = FakeResponse(200, {"listing_id": "lst_1", "listing_name": "Juniper Cabin", "entity_whitelist": []})


class ConfigFlowTests(unittest.IsolatedAsyncioTestCase):
    def make_flow(self, routes: dict[tuple[str, str], Any]) -> config_flow.SmartbnbConfigFlow:
        hass = HomeAssistant()
        hass.http_session = FakeHttpSession(routes)
        flow = config_flow.SmartbnbConfigFlow()
        flow.hass = hass
        self.session = hass.http_session
        return flow

    async def submit(self, flow, cloud_url: str = "https://api.smartbnb.app/", code: str = " ABC123 ") -> dict:
        return await run_flow_step(flow, "user", {CONF_CLOUD_URL: cloud_url, "pairing_code": code})

    def test_flow_is_registered_for_the_domain(self):
        self.assertEqual(config_flow.SmartbnbConfigFlow.domain, DOMAIN)
        self.assertEqual(config_flow.SmartbnbConfigFlow.VERSION, 1)

    async def test_first_step_shows_form_with_url_and_code_fields(self):
        flow = self.make_flow({})
        result = await run_flow_step(flow, "user", None)
        self.assertEqual(result["type"], "form")
        self.assertEqual(result["step_id"], "user")
        self.assertEqual(result["errors"], {})
        keys = {str(key): key for key in result["data_schema"].schema}
        self.assertEqual(set(keys), {CONF_CLOUD_URL, "pairing_code"})
        self.assertEqual(keys[CONF_CLOUD_URL].default, DEFAULT_CLOUD_URL)
        self.assertEqual(self.session.requests, [])

    async def test_pair_success_creates_entry(self):
        # Pairing now continues to the device picker; the entry is created once the host has picked.
        flow = self.make_flow({("POST", "/api/bridge/pair"): PAIR_OK, ("GET", "/api/bridge/config"): CONFIG_OK})
        self.assertEqual((await self.submit(flow))["step_id"], "devices")
        result = await run_flow_step(flow, "devices", {CONF_GUEST_ENTITIES: ["light.porch"]})

        self.assertEqual(result["type"], "create_entry")
        self.assertEqual(result["options"], {CONF_GUEST_ENTITIES: ["light.porch"]})
        self.assertEqual(result["title"], "Juniper Cabin")
        self.assertEqual(result["data"], {
            CONF_CLOUD_URL: "https://api.smartbnb.app",
            CONF_BRIDGE_TOKEN: "brg_secret",
            CONF_LISTING_ID: "lst_1",
            CONF_LISTING_NAME: "Juniper Cabin",
        })
        self.assertEqual(flow.unique_id, "lst_1")

        pair, config = self.session.requests
        self.assertEqual(pair["url"], "https://api.smartbnb.app/api/bridge/pair")
        self.assertEqual(pair["json"], {"pairing_code": "ABC123"})  # whitespace trimmed
        self.assertEqual(pair["timeout"].total, 20)
        self.assertEqual(config["url"], "https://api.smartbnb.app/api/bridge/config")
        self.assertEqual(config["headers"], {"Authorization": "Bearer brg_secret"})

    async def test_listing_name_lookup_failure_falls_back(self):
        for outcome in (
            FakeResponse(401), FakeResponse(503), TimeoutError(),
            ha_fakes.ClientConnectionError("offline"), FakeResponse(200, ValueError("invalid JSON")),
            FakeResponse(200, None), FakeResponse(200, []), FakeResponse(200, {"listing_name": 42}),
            FakeResponse(200, {"listing_name": "   "}),
        ):
            with self.subTest(outcome=outcome):
                flow = self.make_flow({("POST", "/api/bridge/pair"): PAIR_OK, ("GET", "/api/bridge/config"): outcome})
                self.assertEqual((await self.submit(flow))["step_id"], "devices")
                result = await run_flow_step(flow, "devices", {})
                self.assertEqual(result["type"], "create_entry")
                self.assertEqual(result["title"], "SmartBNB bridge")
                self.assertEqual(result["data"][CONF_LISTING_NAME], "lst_1")
                self.assertEqual(result["data"][CONF_BRIDGE_TOKEN], "brg_secret")
                self.assertEqual([r["method"] for r in self.session.requests], ["POST", "GET"])
                self.assertLessEqual(self.session.requests[1]["timeout"].total, 3)

    async def test_listing_name_lookup_preserves_cancellation_after_pairing(self):
        flow = self.make_flow({
            ("POST", "/api/bridge/pair"): PAIR_OK,
            ("GET", "/api/bridge/config"): asyncio.CancelledError(),
        })
        with self.assertRaises(asyncio.CancelledError):
            await self.submit(flow)
        self.assertEqual(flow._paired[CONF_BRIDGE_TOKEN], "brg_secret")

    async def test_invalid_code_does_not_create_an_entry(self):
        flow = self.make_flow({("POST", "/api/bridge/pair"): FakeResponse(400, {"error": "Invalid or expired pairing code"})})
        result = await self.submit(flow)
        self.assertEqual(result["type"], "form")
        self.assertIn("base", result["errors"])
        self.assertEqual(len(self.session.requests), 1)

    async def test_invalid_code_shows_invalid_pairing_code(self):
        flow = self.make_flow({("POST", "/api/bridge/pair"): FakeResponse(400, {"error": "Invalid or expired pairing code"})})
        result = await self.submit(flow)
        self.assertEqual(result["errors"], {"base": "invalid_pairing_code"})

    async def test_server_error_shows_cannot_connect(self):
        flow = self.make_flow({("POST", "/api/bridge/pair"): FakeResponse(503)})
        result = await self.submit(flow)
        self.assertEqual(result["errors"], {"base": "cannot_connect"})

    async def test_unreachable_server_shows_cannot_connect(self):
        flow = self.make_flow({("POST", "/api/bridge/pair"): ha_fakes.ClientConnectionError("Connection refused")})
        result = await self.submit(flow)
        self.assertEqual(result["type"], "form")
        self.assertEqual(result["errors"], {"base": "cannot_connect"})

    async def test_unexpected_http_status_shows_cannot_connect(self):
        for status in (401, 404, 429):
            with self.subTest(status=status):
                flow = self.make_flow({("POST", "/api/bridge/pair"): FakeResponse(status)})
                result = await self.submit(flow)
                self.assertEqual(result["errors"], {"base": "cannot_connect"})

    async def test_malformed_pair_response_shows_unknown(self):
        for body in ({"listingId": "lst_1"}, ValueError("not json")):
            with self.subTest(body=repr(body)):
                flow = self.make_flow({("POST", "/api/bridge/pair"): FakeResponse(200, body)})
                result = await self.submit(flow)
                self.assertEqual(result["type"], "form")
                self.assertEqual(result["errors"], {"base": "unknown"})

    async def test_failed_attempt_shows_the_form_again_with_same_fields(self):
        flow = self.make_flow({("POST", "/api/bridge/pair"): ha_fakes.ClientConnectionError("down")})
        result = await self.submit(flow)
        self.assertEqual(result["step_id"], "user")
        self.assertEqual({str(k) for k in result["data_schema"].schema}, {CONF_CLOUD_URL, "pairing_code"})

    async def test_already_paired_listing_does_not_create_a_second_entry(self):
        flow = self.make_flow({("POST", "/api/bridge/pair"): PAIR_OK, ("GET", "/api/bridge/config"): CONFIG_OK})
        entry = ConfigEntry(
            "e1", {CONF_BRIDGE_TOKEN: "old", CONF_LISTING_NAME: "Cabin"},
            unique_id="lst_1", options={CONF_GUEST_ENTITIES: ["light.porch"]},
        )
        flow.hass.config_entries.entries.append(entry)
        result = await self.submit(flow)
        self.assertNotEqual(result["type"], "create_entry")
        self.assertEqual(entry.data[CONF_BRIDGE_TOKEN], "brg_secret")
        self.assertEqual(entry.data[CONF_CLOUD_URL], "https://api.smartbnb.app")
        self.assertEqual(entry.data[CONF_LISTING_NAME], "Cabin")
        self.assertEqual(entry.options[CONF_GUEST_ENTITIES], ["light.porch"])
        self.assertEqual(len(self.session.requests), 1)

    async def test_already_paired_listing_aborts(self):
        flow = self.make_flow({("POST", "/api/bridge/pair"): PAIR_OK, ("GET", "/api/bridge/config"): CONFIG_OK})
        flow.hass.config_entries.entries.append(ConfigEntry("e1", {}, unique_id="lst_1"))
        result = await self.submit(flow)
        self.assertEqual(result, {"type": "abort", "reason": "already_configured"})


class DevicePickerTests(unittest.IsolatedAsyncioTestCase):
    """After pairing, the host picks the devices SmartBNB may see and control."""

    make_flow = ConfigFlowTests.make_flow
    submit = ConfigFlowTests.submit

    async def paired_flow(self) -> config_flow.SmartbnbConfigFlow:
        flow = self.make_flow({("POST", "/api/bridge/pair"): PAIR_OK, ("GET", "/api/bridge/config"): CONFIG_OK})
        result = await self.submit(flow)
        self.assertEqual(result["type"], "form")
        self.assertEqual(result["step_id"], "devices")
        self.picker = result
        return flow

    async def test_pairing_asks_which_devices_to_share_before_creating_the_entry(self):
        await self.paired_flow()
        keys = {str(key): key for key in self.picker["data_schema"].schema}
        self.assertEqual(set(keys), {CONF_GUEST_ENTITIES})
        self.assertEqual(keys[CONF_GUEST_ENTITIES].default, [])
        entity_selector = self.picker["data_schema"].schema[keys[CONF_GUEST_ENTITIES]]
        self.assertIsInstance(entity_selector, ha_fakes.EntitySelector)
        self.assertTrue(entity_selector.config["multiple"])
        # Locks are off until the host turns them on in the options.
        self.assertEqual(set(entity_selector.domains), {"light", "switch", "climate", "cover", "scene", "fan"})

    async def test_picker_rejects_entities_outside_shareable_domains(self):
        await self.paired_flow()
        schema = self.picker["data_schema"]
        self.assertEqual(schema({CONF_GUEST_ENTITIES: ["light.porch"]}), {CONF_GUEST_ENTITIES: ["light.porch"]})
        for bad in (["lock.front_door"], ["camera.porch"], ["script.unlock_all"], "light.porch"):
            with self.subTest(bad=bad):
                with self.assertRaises(ha_fakes.Invalid):
                    schema({CONF_GUEST_ENTITIES: bad})

    async def test_picks_are_saved_as_options(self):
        flow = await self.paired_flow()
        result = await run_flow_step(flow, "devices", {CONF_GUEST_ENTITIES: ["light.porch", "fan.bedroom"]})
        self.assertEqual(result["type"], "create_entry")
        self.assertEqual(result["data"][CONF_BRIDGE_TOKEN], "brg_secret")
        self.assertEqual(result["options"], {CONF_GUEST_ENTITIES: ["light.porch", "fan.bedroom"]})

    async def test_picking_nothing_shares_nothing(self):
        flow = await self.paired_flow()
        result = await run_flow_step(flow, "devices", {})
        self.assertEqual(result["type"], "create_entry")
        self.assertEqual(result["options"], {CONF_GUEST_ENTITIES: []})


class OptionsFlowTests(unittest.IsolatedAsyncioTestCase):
    def make_options_flow(self, options: dict[str, Any] | None = None) -> config_flow.SmartbnbOptionsFlow:
        entry = ConfigEntry("e1", {}, unique_id="lst_1", options=options)
        flow = config_flow.SmartbnbConfigFlow.async_get_options_flow(entry)
        flow.hass = HomeAssistant()
        return flow

    def test_config_flow_returns_options_flow_handler(self):
        entry = ConfigEntry("e1", {})
        flow = config_flow.SmartbnbConfigFlow.async_get_options_flow(entry)
        self.assertIsInstance(flow, config_flow.SmartbnbOptionsFlow)

    async def test_init_step_shows_allow_locks_defaulting_to_false(self):
        flow = self.make_options_flow()
        result = await run_flow_step(flow, "init", None)
        self.assertEqual(result["type"], "form")
        self.assertEqual(result["step_id"], "init")
        self.assertEqual(result["errors"], {})
        schema = result["data_schema"].schema
        keys = {str(key): key for key in schema}
        self.assertEqual(set(keys), {CONF_ALLOW_LOCKS, CONF_REPORT_ERRORS})
        self.assertIs(keys[CONF_ALLOW_LOCKS].default, False)
        self.assertIs(schema[keys[CONF_ALLOW_LOCKS]], bool)

    async def test_init_step_reflects_saved_allow_locks_value(self):
        flow = self.make_options_flow({CONF_ALLOW_LOCKS: True})
        result = await run_flow_step(flow, "init", None)
        keys = {str(key): key for key in result["data_schema"].schema}
        self.assertIs(keys[CONF_ALLOW_LOCKS].default, True)

    async def test_submitting_options_saves_allow_locks(self):
        # The init step now leads to the device picker; allow_locks is saved when that is submitted.
        for value in (True, False):
            with self.subTest(allow_locks=value):
                flow = self.make_options_flow()
                result = await run_flow_step(flow, "init", {CONF_ALLOW_LOCKS: value})
                self.assertEqual(result["step_id"], "devices")
                result = await run_flow_step(flow, "devices", {})
                self.assertEqual(result["type"], "create_entry")
                self.assertEqual(result["title"], "")
                self.assertIs(result["data"][CONF_ALLOW_LOCKS], value)

    async def test_options_schema_validates_boolean_and_defaults_to_false(self):
        flow = self.make_options_flow()
        result = await run_flow_step(flow, "init", None)
        schema = result["data_schema"]
        self.assertEqual(schema({}), {CONF_ALLOW_LOCKS: False, CONF_REPORT_ERRORS: False})
        self.assertEqual(schema({CONF_ALLOW_LOCKS: True}), {CONF_ALLOW_LOCKS: True, CONF_REPORT_ERRORS: False})
        with self.assertRaises(ha_fakes.Invalid):
            schema({CONF_ALLOW_LOCKS: "yes"})


class OptionsDevicePickerTests(unittest.IsolatedAsyncioTestCase):
    make_options_flow = OptionsFlowTests.make_options_flow

    async def devices_step(self, saved: dict[str, Any] | None = None, **init: Any) -> tuple[Any, dict]:
        flow = self.make_options_flow(saved)
        result = await run_flow_step(flow, "init", {CONF_ALLOW_LOCKS: False, CONF_REPORT_ERRORS: False, **init})
        self.assertEqual(result["step_id"], "devices")
        return flow, result

    @staticmethod
    def fields(result: dict) -> dict[str, Any]:
        return {str(key): (key, validator) for key, validator in result["data_schema"].schema.items()}

    async def test_report_errors_is_offered_and_off_by_default(self):
        flow = self.make_options_flow()
        result = await run_flow_step(flow, "init", None)
        keys = {str(key): key for key in result["data_schema"].schema}
        self.assertIs(keys[CONF_REPORT_ERRORS].default, False)
        flow, _ = await self.devices_step(report_errors=True)
        result = await run_flow_step(flow, "devices", {})
        self.assertIs(result["data"][CONF_REPORT_ERRORS], True)

    async def test_picker_offers_locks_only_when_locks_are_on(self):
        _, off = await self.devices_step(allow_locks=False)
        self.assertEqual(set(self.fields(off)), {CONF_GUEST_ENTITIES})
        self.assertNotIn("lock", self.fields(off)[CONF_GUEST_ENTITIES][1].domains)

        _, on = await self.devices_step(allow_locks=True)
        fields = self.fields(on)
        self.assertEqual(set(fields), {CONF_GUEST_ENTITIES, CONF_KEYPAD_LOCKS, CONF_KEYPAD_SLOT})
        self.assertIn("lock", fields[CONF_GUEST_ENTITIES][1].domains)
        self.assertEqual(fields[CONF_KEYPAD_LOCKS][1].domains, ["lock"])
        self.assertTrue(fields[CONF_KEYPAD_LOCKS][1].config["multiple"])
        slot_key, slot_selector = fields[CONF_KEYPAD_SLOT]
        self.assertEqual(slot_key.default, 10)
        self.assertEqual((slot_selector.config["min"], slot_selector.config["max"]), (1, 250))

    async def test_picker_shows_current_picks(self):
        saved = {CONF_ALLOW_LOCKS: True, CONF_GUEST_ENTITIES: ["light.porch", "lock.front_door"],
                 CONF_KEYPAD_LOCKS: ["lock.front_door"], CONF_KEYPAD_SLOT: 30}
        _, result = await self.devices_step(saved, allow_locks=True)
        fields = self.fields(result)
        self.assertEqual(fields[CONF_GUEST_ENTITIES][0].default, ["light.porch", "lock.front_door"])
        self.assertEqual(fields[CONF_KEYPAD_LOCKS][0].default, ["lock.front_door"])
        self.assertEqual(fields[CONF_KEYPAD_SLOT][0].default, 30)

    async def test_saving_with_locks_on_keeps_locks_and_keypad_settings(self):
        flow, _ = await self.devices_step(allow_locks=True)
        result = await run_flow_step(flow, "devices", {
            CONF_GUEST_ENTITIES: ["light.porch", "lock.front_door"],
            CONF_KEYPAD_LOCKS: ["lock.front_door", "lock.back_door"],
            CONF_KEYPAD_SLOT: 25.0,  # number selectors return floats
        })
        self.assertEqual(result["data"], {
            CONF_ALLOW_LOCKS: True,
            CONF_REPORT_ERRORS: False,
            CONF_GUEST_ENTITIES: ["light.porch", "lock.front_door"],
            CONF_KEYPAD_LOCKS: ["lock.front_door", "lock.back_door"],
            CONF_KEYPAD_SLOT: 25,
        })
        self.assertIsInstance(result["data"][CONF_KEYPAD_SLOT], int)

    async def test_turning_locks_off_drops_picked_locks_and_keypad_locks(self):
        saved = {CONF_ALLOW_LOCKS: True, CONF_GUEST_ENTITIES: ["light.porch", "lock.front_door"],
                 CONF_KEYPAD_LOCKS: ["lock.front_door"]}
        flow, result = await self.devices_step(saved, allow_locks=False)
        self.assertEqual(self.fields(result)[CONF_GUEST_ENTITIES][0].default, ["light.porch"])
        # Even if a lock is submitted anyway (e.g. a stale form), it is not saved.
        result = await run_flow_step(flow, "devices", {CONF_GUEST_ENTITIES: ["light.porch", "lock.front_door"]})
        self.assertEqual(result["data"][CONF_GUEST_ENTITIES], ["light.porch"])
        self.assertEqual(result["data"][CONF_KEYPAD_LOCKS], [])
        self.assertIs(result["data"][CONF_ALLOW_LOCKS], False)

    async def test_picking_nothing_saves_an_empty_list(self):
        flow, _ = await self.devices_step({CONF_GUEST_ENTITIES: ["light.porch"]})
        result = await run_flow_step(flow, "devices", {CONF_GUEST_ENTITIES: []})
        self.assertEqual(result["data"][CONF_GUEST_ENTITIES], [])


if __name__ == "__main__":
    unittest.main()

"""Outbound WebSocket bridge to SmartBNB cloud."""

from __future__ import annotations

import asyncio
import json
import logging
import random
import re
import time
import traceback
from collections import deque
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

import aiohttp
from homeassistant.components import persistent_notification
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.event import (
    async_call_later,
    async_track_state_change_event,
    async_track_time_interval,
)
from homeassistant.helpers.storage import Store

from .const import (
    ALLOWED_DOMAINS,
    ALLOWED_SERVICE_DATA,
    ALLOWED_SERVICES,
    CONF_ALLOW_LOCKS,
    CONF_BRIDGE_TOKEN,
    CONF_CLOUD_URL,
    CONF_GUEST_ENTITIES,
    CONF_KEYPAD_LOCKS,
    CONF_KEYPAD_SLOT,
    CONF_LISTING_ID,
    CONF_REPORT_ERRORS,
    DEFAULT_ALLOW_LOCKS,
    DEFAULT_KEYPAD_SLOT,
    DOMAIN,
    EVENT_KEYPAD_CODE,
    LOCK_ALLOWED_SERVICES,
    LOCK_DOMAIN,
    MAX_KEYPAD_SLOT,
    MIN_KEYPAD_SLOT,
    STORAGE_VERSION,
    ZWAVE_JS_DOMAIN,
)
from .protocol import validate_cloud_message, validate_ha_message, validators

_LOGGER = logging.getLogger(__name__)

# Reconnect policy. Every SmartBNB deploy restarts the cloud and drops every bridge at once, so retries are
# jittered: a fixed delay made every Home Assistant in the fleet reconnect in the same instant, again and again.
RECONNECT_BASE_SECONDS = 2.0
RECONNECT_MAX_SECONDS = 60.0
# A connection that stayed up this long counts as healthy and resets the backoff.
STABLE_CONNECTION_SECONDS = 60.0
# Close codes the cloud sends when it restarts on purpose (1012 service restart, 1001 going away): come back
# quickly, spread over a few seconds.
RESTART_CLOSE_CODES = frozenset({1001, 1012})
RESTART_RECONNECT_SECONDS = (0.5, 3.0)
# Network trouble, not a bug: log it without a stack trace.
EXPECTED_CONNECTION_ERRORS = (aiohttp.ClientError, asyncio.TimeoutError, OSError)

# Tell the host in Home Assistant once the cloud has been unreachable this long.
UNREACHABLE_NOTIFY_SECONDS = 600.0
# Commands carry an expiry; allow this much clock difference between the cloud and Home Assistant.
COMMAND_CLOCK_SKEW = timedelta(seconds=2)
# Many state changes in a burst (a scene, a dimmer being dragged) become one devices message.
STATE_PUSH_DEBOUNCE_SECONDS = 1.0
KEYPAD_CHECK_INTERVAL = timedelta(minutes=1)

# Opt-in error reports: at most this many per hour, and an identical message only once an hour.
ERROR_REPORT_LIMIT = 10
ERROR_REPORT_WINDOW_SECONDS = 3600.0
ERROR_REPORT_MESSAGE_CHARS = 2000
ERROR_REPORT_TRACEBACK_CHARS = 8000

DEVICE_ATTRIBUTES = frozenset(
    {
        "brightness",
        "temperature",
        "current_temperature",
        "hvac_mode",
        "hvac_modes",
        "min_temp",
        "max_temp",
        "percentage",
        "current_position",
    }
)

# Anything in an error report that could be a credential: URL query strings (the bridge token travels in one),
# "token=…"/"Bearer …" style values, JWTs, and long mixed letter-and-digit strings.
_URL_QUERY = re.compile(r"\?[^\s'\"<>]+")
_SECRET_VALUE = re.compile(
    r"(?i)\b(bearer|token|access_token|bridge_token|authorization|api[_-]?key|secret|password)"
    r"(['\"]?\s*[=:]\s*['\"]?|\s+)((?:bearer\s+)?[^\s'\",&;)]+)"
)
_JWT = re.compile(r"\beyJ[\w-]*\.[\w-]+(?:\.[\w-]*)?")
_TOKEN_LIKE = re.compile(r"\b(?=[\w-]*\d)(?=[\w-]*[A-Za-z])[\w-]{20,}\b")
_REDACTED = "<redacted>"


def _read_integration_version() -> str:
    try:
        with (Path(__file__).parent / "manifest.json").open(encoding="utf-8") as fp:
            return str(json.load(fp).get("version", "unknown"))[:32]
    except (OSError, ValueError):
        return "unknown"


INTEGRATION_VERSION = _read_integration_version()


def retry_delay(failures: int) -> float:
    """Seconds to wait after `failures` consecutive failed attempts (0 = the first): exponential, half jittered."""
    ceiling = min(RECONNECT_MAX_SECONDS, RECONNECT_BASE_SECONDS * 2**failures)
    return ceiling / 2 + random.uniform(0, ceiling / 2)


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def parse_time(value: Any) -> datetime | None:
    """An ISO 8601 time with a UTC offset, or None. Times without an offset are ambiguous and rejected."""
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        return None
    return parsed


class SmartbnbBridge:
    """Maintain an outbound connection to SmartBNB cloud."""

    def __init__(
        self,
        hass: HomeAssistant,
        entry_data: dict[str, Any],
        options: dict[str, Any] | None = None,
        *,
        entry_id: str | None = None,
    ) -> None:
        options = options or {}
        self.hass = hass
        self.cloud_url = entry_data[CONF_CLOUD_URL].rstrip("/")
        self.bridge_token = entry_data[CONF_BRIDGE_TOKEN]
        self.entry_id = entry_id or str(entry_data.get(CONF_LISTING_ID) or "default")
        self.allow_locks = options.get(CONF_ALLOW_LOCKS, DEFAULT_ALLOW_LOCKS) is True
        self.report_errors = options.get(CONF_REPORT_ERRORS) is True
        # What the host picked in Home Assistant. The cloud's whitelist can only narrow this, never widen it.
        self._picked_entities = _entity_list(options.get(CONF_GUEST_ENTITIES))
        self._picked_keypad_locks = _entity_list(options.get(CONF_KEYPAD_LOCKS))
        self.keypad_slot = _keypad_slot(options.get(CONF_KEYPAD_SLOT))
        self.entity_whitelist: list[str] = []
        self._task: asyncio.Task | None = None
        self._ws: aiohttp.ClientWebSocketResponse | None = None
        self._stop = asyncio.Event()

        # Stay schedule and the keypad codes already on each lock; persisted so codes change on time while
        # the cloud or the internet is down, and are not re-sent after a restart.
        self._store = Store(hass, STORAGE_VERSION, f"{DOMAIN}.{self.entry_id}", private=True)
        self._stays: list[dict[str, str]] = []
        self._applied_codes: dict[str, dict[str, Any]] = {}
        self._keypad_lock = asyncio.Lock()
        self._keypad_tasks: set[asyncio.Task] = set()
        self._unsub_keypad_timer: Any = None

        self._unsub_state_changes: Any = None
        self._cancel_device_push: Any = None

        self._offline_since: float | None = None
        self._unreachable_notified = False

        self._report_times: deque[float] = deque()
        self._reported_messages: dict[str, float] = {}

    # ------------------------------------------------------------------
    # What the host shares
    # ------------------------------------------------------------------
    def _allowed_domains(self) -> set[str]:
        if self.allow_locks:
            return ALLOWED_DOMAINS | {LOCK_DOMAIN}
        return ALLOWED_DOMAINS

    def _allowed_services_for(self, domain: str) -> set[str]:
        if domain == LOCK_DOMAIN and self.allow_locks:
            return LOCK_ALLOWED_SERVICES
        return ALLOWED_SERVICES.get(domain, set())

    @property
    def guest_entities(self) -> list[str]:
        """Entities the host shares, minus any whose domain is not allowed (locks when allow_locks is off)."""
        allowed = self._allowed_domains()
        return [entity_id for entity_id in self._picked_entities if _domain(entity_id) in allowed]

    @property
    def keypad_locks(self) -> list[str]:
        if not self.allow_locks:
            return []
        return [entity_id for entity_id in self._picked_keypad_locks if _domain(entity_id) == LOCK_DOMAIN]

    @property
    def _notification_id(self) -> str:
        return f"{DOMAIN}_cloud_unreachable_{self.entry_id}"

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------
    async def async_start(self) -> None:
        await self.hass.async_add_executor_job(validators)
        self._stop.clear()
        await self._async_load_schedule()
        if self._unsub_keypad_timer is None:
            self._unsub_keypad_timer = async_track_time_interval(
                self.hass, self._async_keypad_tick, KEYPAD_CHECK_INTERVAL
            )
        self._schedule_keypad_check()
        if self._task is None:
            # The long-lived reader must not hold up Home Assistant's startup drain.
            self._task = self.hass.async_create_background_task(
                self._run(), f"SmartBNB bridge {self.entry_id}"
            )

    async def async_stop(self) -> None:
        self._stop.set()
        if self._unsub_keypad_timer is not None:
            self._unsub_keypad_timer()
            self._unsub_keypad_timer = None
        self._unsubscribe_state_changes()
        for task in list(self._keypad_tasks):
            task.cancel()
        if self._keypad_tasks:
            await asyncio.gather(*self._keypad_tasks, return_exceptions=True)
        if self._unreachable_notified:
            persistent_notification.async_dismiss(self.hass, self._notification_id)
            self._unreachable_notified = False
        ws = self._ws
        if ws is not None and not ws.closed:
            await ws.close()
        if self._task:
            task = self._task
            self._task = None
            if not task.done() and ws is None:
                task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass

    async def _run(self) -> None:
        ws_url = self.cloud_url.replace("https://", "wss://").replace("http://", "ws://")
        query = urlencode({"token": self.bridge_token, "protocol": "1"})
        ws_url = f"{ws_url}/api/bridge/ws?{query}"
        failures = 0

        while not self._stop.is_set():
            session = aiohttp.ClientSession()
            close_code: int | None = None
            connected_at: float | None = None
            try:
                async with session.ws_connect(ws_url, heartbeat=30) as ws:
                    self._ws = ws
                    if self._stop.is_set():
                        break
                    connected_at = time.monotonic()
                    _LOGGER.info("Connected to SmartBNB cloud bridge")
                    self._note_connected()
                    self.entity_whitelist = []
                    self._subscribe_state_changes()
                    # The initial set_whitelist requests a complete report. Use
                    # the normal debounce as a fallback if that frame is missing.
                    self._schedule_device_push()

                    async for message in ws:
                        if message.type != aiohttp.WSMsgType.TEXT:
                            continue
                        try:
                            parsed = json.loads(message.data)
                        except (json.JSONDecodeError, TypeError):
                            # The frame may carry stay codes: its content goes to debug only.
                            _LOGGER.warning("Rejected malformed cloud bridge message")
                            _LOGGER.debug("Malformed cloud bridge message: %s", message.data)
                            continue
                        await self._handle_message(ws, parsed)
                    close_code = ws.close_code
            except EXPECTED_CONNECTION_ERRORS as err:
                if not self._stop.is_set():
                    # Warn once per outage; repeated failures while the cloud is down go to debug.
                    log = _LOGGER.warning if failures == 0 else _LOGGER.debug
                    log("SmartBNB cloud unreachable (%s); retrying", err or type(err).__name__)
            except Exception:
                if not self._stop.is_set():
                    _LOGGER.exception("SmartBNB bridge failed unexpectedly; retrying")
            finally:
                self._ws = None
                self._unsubscribe_state_changes()
                await session.close()

            if self._stop.is_set():
                break

            self._note_offline()
            if connected_at is not None and time.monotonic() - connected_at >= STABLE_CONNECTION_SECONDS:
                failures = 0
            if close_code in RESTART_CLOSE_CODES:
                delay = random.uniform(*RESTART_RECONNECT_SECONDS)
                _LOGGER.info("SmartBNB cloud is restarting; reconnecting in %.1fs", delay)
            else:
                delay = retry_delay(failures)
                failures += 1
                if connected_at is not None:
                    _LOGGER.info("SmartBNB cloud closed the connection (code %s); reconnecting in %.1fs", close_code, delay)

            try:
                await asyncio.wait_for(self._stop.wait(), timeout=delay)
            except TimeoutError:
                continue

    # ------------------------------------------------------------------
    # Cloud reachability notification
    # ------------------------------------------------------------------
    def _note_connected(self) -> None:
        self._offline_since = None
        if self._unreachable_notified:
            persistent_notification.async_dismiss(self.hass, self._notification_id)
            self._unreachable_notified = False

    def _note_offline(self) -> None:
        now = time.monotonic()
        if self._offline_since is None:
            self._offline_since = now
        if not self._unreachable_notified and now - self._offline_since >= UNREACHABLE_NOTIFY_SECONDS:
            persistent_notification.async_create(
                self.hass,
                "Home Assistant has not been able to reach SmartBNB for over 10 minutes, so guests can't "
                "control your devices right now. Check this Home Assistant's internet connection. Keypad codes "
                "for stays still change on schedule. This message goes away once SmartBNB is reachable again.",
                title="SmartBNB is unreachable",
                notification_id=self._notification_id,
            )
            self._unreachable_notified = True

    # ------------------------------------------------------------------
    # Cloud messages
    # ------------------------------------------------------------------
    async def _handle_message(self, ws: aiohttp.ClientWebSocketResponse, message: dict[str, Any]) -> None:
        try:
            await self._dispatch_message(ws, message)
        except EXPECTED_CONNECTION_ERRORS:
            raise
        except Exception as err:
            _LOGGER.exception("Failed to handle a SmartBNB cloud message")
            await self._async_report_error(err, ws)

    async def _dispatch_message(self, ws: aiohttp.ClientWebSocketResponse, message: dict[str, Any]) -> None:
        try:
            validate_cloud_message(message)
        except Exception:
            # set_stays carries door codes, so the full message only goes to debug.
            msg_type = message.get("type") if isinstance(message, dict) else None
            _LOGGER.warning("Rejected invalid cloud bridge message (type %s)", msg_type)
            _LOGGER.debug("Invalid cloud bridge message: %s", message)
            return

        msg_type = message.get("type")
        request_id = message.get("id")

        if msg_type == "sync_devices":
            await self._send_devices(ws)
            return

        if msg_type == "set_whitelist":
            payload = message.get("payload")
            if isinstance(payload, list):
                self.entity_whitelist = [str(item) for item in payload]
            await self._send_devices(ws)
            return

        if msg_type == "set_stays":
            await self._async_set_stays(message.get("payload") or [])
            return

        if msg_type != "call_service" or not request_id:
            return

        payload = message.get("payload") or {}
        entity_id = str(payload.get("entity_id", ""))
        action = str(payload.get("action", ""))
        data = payload.get("data") or {}

        if "expires_at" in payload:
            deadline = parse_time(payload.get("expires_at"))
            if deadline is None:
                await self._send_error(ws, request_id, "Invalid command expiry")
                return
            if utcnow() > deadline + COMMAND_CLOCK_SKEW:
                # Never run a command late: an unlock must not happen after the guest has walked away.
                await self._send_error(ws, request_id, "Command expired")
                return

        try:
            result = await self._call_service(entity_id, action, data)
            response = {"type": "response", "id": request_id, "payload": result}
            validate_ha_message(response)
            await ws.send_str(json.dumps(response))
        except Exception as err:
            await self._send_error(ws, request_id, str(err))

    async def _send_error(self, ws: aiohttp.ClientWebSocketResponse, request_id: str, text: str) -> None:
        error_message = {"type": "error", "id": request_id, "payload": text}
        validate_ha_message(error_message)
        await ws.send_str(json.dumps(error_message))

    async def _call_service(
        self, entity_id: str, action: str, data: dict[str, Any]
    ) -> dict[str, Any]:
        # Both lists must allow it: the host's pick in Home Assistant and the cloud's whitelist.
        if entity_id not in self.entity_whitelist or entity_id not in self._picked_entities:
            raise RuntimeError("Entity not allowed")

        state = self.hass.states.get(entity_id)
        if not state:
            raise RuntimeError("Entity not found")

        domain = _domain(entity_id)
        if domain not in self._allowed_domains():
            raise RuntimeError("Unsupported domain")
        if action not in self._allowed_services_for(domain):
            raise RuntimeError("Unsupported action")
        # The state can change between a guest opening a control and tapping it.
        # An unknown state alone is normal for stateless devices such as scenes.
        if state.state == "unavailable" or (domain == LOCK_DOMAIN and state.state == "unknown"):
            raise RuntimeError("Device unavailable")

        allowed_keys = ALLOWED_SERVICE_DATA.get((domain, action), set())
        # entity_id goes last so guest-supplied data can never retarget the call.
        service_data = {
            key: value
            for key, value in data.items()
            if key in allowed_keys and key != "entity_id"
        }
        await self.hass.services.async_call(
            domain,
            action,
            {**service_data, "entity_id": entity_id},
            blocking=True,
        )

        updated = self.hass.states.get(entity_id)
        return {"success": True, "state": updated.state if updated else "unknown"}

    # ------------------------------------------------------------------
    # Devices
    # ------------------------------------------------------------------
    async def _send_devices(self, ws: aiohttp.ClientWebSocketResponse) -> None:
        self._cancel_pending_push()
        devices = self._serialize_devices()
        message = {"type": "devices", "payload": devices, "keypad_codes": bool(self.keypad_locks)}
        validate_ha_message(message)
        await ws.send_str(json.dumps(message))

    def _serialize_devices(self) -> list[dict[str, Any]]:
        entity_registry = er.async_get(self.hass)
        devices: list[dict[str, Any]] = []

        for entity_id in self.guest_entities:
            state = self.hass.states.get(entity_id)
            if state is None:
                continue
            registry_entry = entity_registry.async_get(entity_id)
            friendly_name = (
                registry_entry.name
                if registry_entry and registry_entry.name
                else state.attributes.get("friendly_name", entity_id)
            )

            devices.append(
                {
                    "entity_id": entity_id,
                    "friendly_name": friendly_name,
                    "domain": _domain(entity_id),
                    "state": state.state,
                    "attributes": {
                        key: value
                        for key, value in state.attributes.items()
                        if key in DEVICE_ATTRIBUTES
                    },
                }
            )

        devices.sort(key=lambda item: item["friendly_name"])
        return devices

    def _subscribe_state_changes(self) -> None:
        self._unsubscribe_state_changes()
        entity_ids = self.guest_entities
        if entity_ids:
            self._unsub_state_changes = async_track_state_change_event(
                self.hass, entity_ids, self._schedule_device_push
            )

    def _unsubscribe_state_changes(self) -> None:
        if self._unsub_state_changes is not None:
            self._unsub_state_changes()
            self._unsub_state_changes = None
        self._cancel_pending_push()

    def _cancel_pending_push(self) -> None:
        if self._cancel_device_push is not None:
            self._cancel_device_push()
            self._cancel_device_push = None

    @callback
    def _schedule_device_push(self, _event: Any = None) -> None:
        if self._ws is None:
            return
        self._cancel_pending_push()
        self._cancel_device_push = async_call_later(
            self.hass, STATE_PUSH_DEBOUNCE_SECONDS, self._push_devices_after_debounce
        )

    @callback
    def _push_devices_after_debounce(self, _now: Any) -> None:
        self._cancel_device_push = None
        self.hass.async_create_task(self._async_push_devices())

    async def _async_push_devices(self) -> None:
        ws = self._ws
        if ws is None or ws.closed:
            return
        try:
            await self._send_devices(ws)
        except EXPECTED_CONNECTION_ERRORS as err:
            _LOGGER.debug("Could not push device states: %s", err)
        except Exception as err:
            _LOGGER.exception("Failed to push device states to SmartBNB")
            await self._async_report_error(err, ws)

    # ------------------------------------------------------------------
    # Stay schedule and keypad codes
    # ------------------------------------------------------------------
    async def _async_load_schedule(self) -> None:
        stored = await self._store.async_load()
        if not isinstance(stored, dict):
            return
        stays = stored.get("stays")
        if isinstance(stays, list):
            self._stays = [
                {"checkin": s["checkin"], "checkout": s["checkout"], "code": s["code"]}
                for s in stays
                if isinstance(s, dict) and all(isinstance(s.get(key), str) for key in ("checkin", "checkout", "code"))
            ]
        applied = stored.get("applied")
        if isinstance(applied, dict):
            self._applied_codes = {
                str(entity_id): {"slot": value.get("slot"), "code": value.get("code")}
                for entity_id, value in applied.items()
                if isinstance(value, dict)
            }

    async def _async_save_schedule(self) -> None:
        await self._store.async_save({"stays": self._stays, "applied": self._applied_codes})

    async def _async_set_stays(self, payload: list[dict[str, Any]]) -> None:
        stays: list[dict[str, str]] = []
        for stay in payload:
            checkin, checkout = parse_time(stay.get("checkin")), parse_time(stay.get("checkout"))
            if checkin is None or checkout is None or checkout <= checkin:
                # Keep the schedule we have rather than apply part of a broken one.
                _LOGGER.warning("Rejected stay schedule from SmartBNB: a stay has invalid check-in or checkout times")
                return
            stays.append({"checkin": stay["checkin"], "checkout": stay["checkout"], "code": stay["code"]})
        self._stays = stays
        await self._async_save_schedule()
        _LOGGER.debug("Stored %d stays from SmartBNB", len(stays))
        self._schedule_keypad_check()

    def _active_code(self, now: datetime) -> str | None:
        """The code of the stay in progress; if stays overlap, the one that started last."""
        active: tuple[datetime, str] | None = None
        for stay in self._stays:
            checkin, checkout = parse_time(stay["checkin"]), parse_time(stay["checkout"])
            if checkin is None or checkout is None:
                continue
            if checkin <= now < checkout and (active is None or checkin > active[0]):
                active = (checkin, stay["code"])
        return active[1] if active else None

    def _schedule_keypad_check(self) -> None:
        task = self.hass.async_create_task(self._async_keypad_tick())
        self._keypad_tasks.add(task)
        task.add_done_callback(self._keypad_tasks.discard)

    async def _async_keypad_tick(self, _now: Any = None) -> None:
        try:
            await self._async_apply_keypad_codes()
        except Exception as err:
            _LOGGER.exception("Failed to update SmartBNB keypad codes")
            await self._async_report_error(err)

    async def _async_apply_keypad_codes(self) -> None:
        async with self._keypad_lock:
            desired = self._active_code(utcnow())
            slot = self.keypad_slot
            targets = self.keypad_locks
            changed = False

            # Locks the host stopped using (or locks turned off): take our code off them.
            for entity_id in [e for e in self._applied_codes if e not in targets]:
                previous = self._applied_codes[entity_id]
                if previous.get("code") is not None and not await self._async_put_code(
                    entity_id, previous.get("slot"), None
                ):
                    continue
                del self._applied_codes[entity_id]
                changed = True

            for entity_id in targets:
                previous = self._applied_codes.get(entity_id) or {"slot": slot, "code": None}
                if previous.get("code") is not None and previous.get("slot") != slot:
                    # The host moved SmartBNB to another slot: clear the old one first.
                    if not await self._async_put_code(entity_id, previous.get("slot"), None):
                        continue
                    previous = {"slot": slot, "code": None}
                    self._applied_codes[entity_id] = previous
                    changed = True
                if previous.get("code") == desired and (desired is None or previous.get("slot") == slot):
                    continue
                if await self._async_put_code(entity_id, slot, desired):
                    self._applied_codes[entity_id] = {"slot": slot, "code": desired}
                    changed = True

            if changed:
                await self._async_save_schedule()

    async def _async_put_code(self, entity_id: str, slot: Any, code: str | None) -> bool:
        """Set (or with code None, clear) SmartBNB's keypad slot on one lock. Returns whether it worked."""
        action = "set" if code is not None else "clear"
        if self._is_zwave_js(entity_id):
            service = "set_lock_usercode" if code is not None else "clear_lock_usercode"
            service_data: dict[str, Any] = {"entity_id": entity_id, "code_slot": slot}
            if code is not None:
                service_data["usercode"] = code
            try:
                await self.hass.services.async_call(ZWAVE_JS_DOMAIN, service, service_data, blocking=True)
            except HomeAssistantError as err:
                # Usually the lock is asleep or offline; the next check retries. Never log the code.
                _LOGGER.warning(
                    "Could not %s the SmartBNB keypad code on %s (%s); will retry",
                    action, entity_id, type(err).__name__,
                )
                return False
            except Exception as err:
                _LOGGER.exception("Unexpected error updating the SmartBNB keypad code on %s", entity_id)
                await self._async_report_error(err)
                return False

        event_data: dict[str, Any] = {"action": action, "entity_id": entity_id, "slot": slot}
        if code is not None:
            event_data["code"] = code
        self.hass.bus.async_fire(EVENT_KEYPAD_CODE, event_data)
        _LOGGER.info("%s SmartBNB keypad code on %s (slot %s)", "Set" if code else "Cleared", entity_id, slot)
        return True

    def _is_zwave_js(self, entity_id: str) -> bool:
        entry = er.async_get(self.hass).async_get(entity_id)
        return entry is not None and getattr(entry, "platform", None) == ZWAVE_JS_DOMAIN

    # ------------------------------------------------------------------
    # Opt-in error reports
    # ------------------------------------------------------------------
    def _scrub(self, text: str) -> str:
        text = _URL_QUERY.sub("?" + _REDACTED, text)
        text = _SECRET_VALUE.sub(lambda m: f"{m.group(1)}{m.group(2)}{_REDACTED}", text)
        text = _JWT.sub(_REDACTED, text)
        # The bridge token and door codes, wherever they appear.
        secrets = [self.bridge_token] + [stay["code"] for stay in self._stays]
        secrets += [v["code"] for v in self._applied_codes.values() if isinstance(v.get("code"), str)]
        for secret in sorted({s for s in secrets if s}, key=len, reverse=True):
            text = re.sub(rf"(?<!\w){re.escape(secret)}(?!\w)", _REDACTED, text)
        return _TOKEN_LIKE.sub(_REDACTED, text)

    def _allow_report(self, message: str) -> bool:
        now = time.monotonic()
        while self._report_times and now - self._report_times[0] >= ERROR_REPORT_WINDOW_SECONDS:
            self._report_times.popleft()
        for seen, at in list(self._reported_messages.items()):
            if now - at >= ERROR_REPORT_WINDOW_SECONDS:
                del self._reported_messages[seen]
        if message in self._reported_messages or len(self._report_times) >= ERROR_REPORT_LIMIT:
            return False
        self._report_times.append(now)
        self._reported_messages[message] = now
        return True

    async def _async_report_error(
        self, err: BaseException, ws: aiohttp.ClientWebSocketResponse | None = None
    ) -> None:
        if not self.report_errors:
            return
        ws = ws or self._ws
        if ws is None or ws.closed:
            return
        message = self._scrub(f"{type(err).__name__}: {err}")[:ERROR_REPORT_MESSAGE_CHARS]
        if not self._allow_report(message):
            return
        trace = self._scrub("".join(traceback.format_exception(type(err), err, err.__traceback__)))
        if len(trace) > ERROR_REPORT_TRACEBACK_CHARS:
            trace = "…" + trace[-(ERROR_REPORT_TRACEBACK_CHARS - 1):]
        report = {
            "type": "error_report",
            "payload": {"message": message, "traceback": trace, "version": INTEGRATION_VERSION},
        }
        try:
            validate_ha_message(report)
            await ws.send_str(json.dumps(report))
        except Exception:
            _LOGGER.debug("Could not send an error report to SmartBNB", exc_info=True)


def _domain(entity_id: str) -> str:
    return entity_id.split(".", 1)[0]


def _entity_list(value: Any) -> list[str]:
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, (list, tuple)):
        return []
    return [item for item in value if isinstance(item, str) and "." in item]


def _keypad_slot(value: Any) -> int:
    if isinstance(value, bool):
        return DEFAULT_KEYPAD_SLOT
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    if isinstance(value, int) and MIN_KEYPAD_SLOT <= value <= MAX_KEYPAD_SLOT:
        return value
    return DEFAULT_KEYPAD_SLOT

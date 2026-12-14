"""Stdlib-only stand-ins for Home Assistant, aiohttp, voluptuous and jsonschema.

Home Assistant is not installed where these tests run, so this module puts
minimal fake modules into ``sys.modules`` that expose only the surface the
SmartBNB integration touches, then imports the integration as the package
``smartbnb``. Call :func:`load_integration` before importing anything from it.

The fakes model the real behaviour that matters to the integration:
``AbortFlow`` subclasses ``Exception`` (as in Home Assistant, where it is a
``HomeAssistantError``), and the jsonschema fallback is a small draft-07
validator. The integration expands its bundled references before validation.
When the real ``jsonschema`` package is importable it is used instead.
"""

from __future__ import annotations

import asyncio
import copy
import enum
import importlib
import logging
import re
import sys
import types
from pathlib import Path
from typing import Any
from unittest import mock

TESTS_DIR = Path(__file__).resolve().parent
INTEGRATION_DIR = TESTS_DIR.parent
if (INTEGRATION_DIR / "custom_components").is_dir():
    INTEGRATION_DIR = INTEGRATION_DIR / "custom_components" / "smartbnb"
INTEGRATIONS_ROOT = INTEGRATION_DIR.parent
REPO_ROOT = INTEGRATIONS_ROOT.parent


def _module(name: str, **attrs: Any) -> types.ModuleType:
    module = types.ModuleType(name)
    module.__dict__.update(attrs)
    return module


# --------------------------------------------------------------------------
# aiohttp
# --------------------------------------------------------------------------
class ClientError(Exception):
    """Base aiohttp client error."""


class ClientResponseError(ClientError):
    def __init__(self, status: int = 0, message: str = "") -> None:
        super().__init__(f"{status}, message={message!r}")
        self.status = status
        self.message = message


class ClientConnectionError(ClientError):
    pass


class ClientTimeout:
    def __init__(self, total: float | None = None, **kwargs: Any) -> None:
        self.total = total
        self.kwargs = kwargs


class WSMsgType(enum.IntEnum):
    CONTINUATION = 0x0
    TEXT = 0x1
    BINARY = 0x2
    PING = 0x9
    PONG = 0xA
    CLOSE = 0x8
    CLOSING = 0x100
    CLOSED = 0x101
    ERROR = 0x102


class WSMessage:
    def __init__(self, type: WSMsgType, data: Any) -> None:  # noqa: A002 - mirrors aiohttp
        self.type = type
        self.data = data


class ClientWebSocketResponse:
    """Type placeholder; tests use :class:`FakeWebSocket`."""


class ClientSession:
    """Replaced per test with ``mock.patch.object(aiohttp, "ClientSession", ...)``."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        raise ClientConnectionError("no network in tests: patch aiohttp.ClientSession")


# --------------------------------------------------------------------------
# voluptuous
# --------------------------------------------------------------------------
class _Undefined:
    def __repr__(self) -> str:
        return "UNDEFINED"


UNDEFINED = _Undefined()


class Marker(str):
    def __new__(cls, schema: str, default: Any = UNDEFINED, description: str | None = None):
        marker = super().__new__(cls, schema)
        marker.schema = schema
        marker.default = default
        marker.description = description
        return marker


class Required(Marker):
    pass


class Optional(Marker):  # noqa: A001 - mirrors voluptuous
    pass


class Invalid(Exception):
    pass


class Schema:
    def __init__(self, schema: dict[Any, Any], extra: int = 0) -> None:
        self.schema = schema

    def __call__(self, data: dict[str, Any]) -> dict[str, Any]:
        out: dict[str, Any] = {}
        for key, validator in self.schema.items():
            name = str(key)
            if name in data:
                value = data[name]
            elif getattr(key, "default", UNDEFINED) is not UNDEFINED:
                value = key.default
            elif isinstance(key, Required):
                raise Invalid(f"required key not provided @ data['{name}']")
            else:
                continue
            if isinstance(validator, type):
                if not isinstance(value, validator):
                    raise Invalid(f"expected {validator.__name__} for dictionary value @ data['{name}']")
            elif callable(validator):
                value = validator(value)
            out[name] = value
        return out


# --------------------------------------------------------------------------
# jsonschema (fallback; draft-07 subset used by the shared contracts)
# --------------------------------------------------------------------------
class ValidationError(Exception):
    def __init__(self, message: str, path: tuple[Any, ...] = ()) -> None:
        super().__init__(f"{message} at {'/'.join(map(str, path)) or '<root>'}")
        self.message = message
        self.path = path


_ANNOTATIONS = {"$schema", "$id", "$comment", "title", "description", "default", "examples", "format", "definitions", "$defs"}
_TYPES = {
    "object": lambda v: isinstance(v, dict),
    "array": lambda v: isinstance(v, list),
    "string": lambda v: isinstance(v, str),
    "boolean": lambda v: isinstance(v, bool),
    "integer": lambda v: isinstance(v, int) and not isinstance(v, bool),
    "number": lambda v: isinstance(v, (int, float)) and not isinstance(v, bool),
    "null": lambda v: v is None,
}


def _check(instance: Any, schema: Any, path: tuple[Any, ...]) -> None:
    if schema is True or schema == {}:
        return
    if schema is False:
        raise ValidationError("false schema", path)
    unknown = set(schema) - _ANNOTATIONS - {
        "$ref", "type", "const", "enum", "required", "properties", "additionalProperties",
        "items", "minItems", "maxItems", "minLength", "maxLength", "pattern", "minimum",
        "maximum", "anyOf", "oneOf", "allOf",
    }
    if unknown:
        raise NotImplementedError(f"ha_fakes jsonschema does not support {sorted(unknown)}")
    if "type" in schema:
        allowed = schema["type"] if isinstance(schema["type"], list) else [schema["type"]]
        if not any(_TYPES[t](instance) for t in allowed):
            raise ValidationError(f"{instance!r} is not of type {allowed}", path)
    if "const" in schema and not (instance == schema["const"] and type(instance) is type(schema["const"])):
        raise ValidationError(f"{instance!r} != const {schema['const']!r}", path)
    if "enum" in schema and instance not in schema["enum"]:
        raise ValidationError(f"{instance!r} not in enum", path)
    if isinstance(instance, dict):
        for key in schema.get("required", []):
            if key not in instance:
                raise ValidationError(f"{key!r} is a required property", path)
        props = schema.get("properties", {})
        for key, value in instance.items():
            if key in props:
                _check(value, props[key], path + (key,))
            elif "additionalProperties" in schema:
                _check(value, schema["additionalProperties"], path + (key,))
    if isinstance(instance, list):
        if "items" in schema:
            for index, item in enumerate(instance):
                _check(item, schema["items"], path + (index,))
        if len(instance) < schema.get("minItems", 0) or len(instance) > schema.get("maxItems", float("inf")):
            raise ValidationError("array length out of range", path)
    if isinstance(instance, str):
        if len(instance) < schema.get("minLength", 0) or len(instance) > schema.get("maxLength", float("inf")):
            raise ValidationError("string length out of range", path)
        if "pattern" in schema and not re.search(schema["pattern"], instance):
            raise ValidationError("pattern mismatch", path)
    if _TYPES["number"](instance):
        if "minimum" in schema and instance < schema["minimum"]:
            raise ValidationError("below minimum", path)
        if "maximum" in schema and instance > schema["maximum"]:
            raise ValidationError("above maximum", path)

    def passes(sub: Any) -> bool:
        try:
            _check(instance, sub, path)
            return True
        except ValidationError:
            return False

    if "allOf" in schema and not all(passes(s) for s in schema["allOf"]):
        raise ValidationError("allOf failed", path)
    if "anyOf" in schema and not any(passes(s) for s in schema["anyOf"]):
        raise ValidationError("anyOf failed", path)
    if "oneOf" in schema and sum(passes(s) for s in schema["oneOf"]) != 1:
        raise ValidationError("oneOf failed", path)


class Draft7Validator:
    def __init__(self, schema: dict[str, Any]):
        self.schema = schema

    def validate(self, instance: Any) -> None:
        _check(instance, self.schema, ())


# --------------------------------------------------------------------------
# Home Assistant
# --------------------------------------------------------------------------
class HomeAssistantError(Exception):
    pass


class FlowError(HomeAssistantError):
    pass


class AbortFlow(FlowError):
    """Raised to abort a flow; like Home Assistant, it is an ordinary Exception."""

    def __init__(self, reason: str, description_placeholders: dict[str, str] | None = None) -> None:
        super().__init__(f"Flow aborted: {reason}")
        self.reason = reason
        self.description_placeholders = description_placeholders


class State:
    def __init__(self, entity_id: str, state: str, attributes: dict[str, Any] | None = None) -> None:
        self.entity_id = entity_id
        self.state = state
        self.attributes = dict(attributes or {})

    def __repr__(self) -> str:
        return f"<State {self.entity_id}={self.state}>"


class Event:
    def __init__(self, event_type: str, data: dict[str, Any] | None = None) -> None:
        self.event_type = event_type
        self.data = dict(data or {})

    def __repr__(self) -> str:
        return f"<Event {self.event_type} {self.data}>"


class StateMachine:
    """States plus the listeners ``async_track_state_change_event`` registers; ``set`` notifies them."""

    def __init__(self) -> None:
        self._states: dict[str, State] = {}
        self.listeners: list[tuple[set[str], Any]] = []

    def set(self, entity_id: str, state: str, attributes: dict[str, Any] | None = None) -> None:
        old_state = self._states.get(entity_id)
        self._states[entity_id] = State(entity_id, state, attributes)
        event = Event("state_changed", {"entity_id": entity_id, "old_state": old_state, "new_state": self._states[entity_id]})
        for entity_ids, action in list(self.listeners):
            if entity_id in entity_ids:
                action(event)

    def get(self, entity_id: str) -> State | None:
        return self._states.get(entity_id)

    def async_all(self) -> list[State]:
        return list(self._states.values())


class ServiceRegistry:
    def __init__(self) -> None:
        self.async_call = mock.AsyncMock(return_value=None)


class EventBus:
    """Records fired events in ``fired``."""

    def __init__(self) -> None:
        self.fired: list[Event] = []

    def async_fire(self, event_type: str, event_data: dict[str, Any] | None = None, **kwargs: Any) -> None:
        self.fired.append(Event(event_type, copy.deepcopy(event_data)))


class HomeAssistant:
    def __init__(self) -> None:
        self.data: dict[str, Any] = {}
        self.states = StateMachine()
        self.services = ServiceRegistry()
        self.bus = EventBus()
        self.config_entries = ConfigEntries()
        self.entity_registry = EntityRegistry()
        self.http_session: Any = None
        # helpers.storage: key -> saved data (what is on disk under .storage/).
        self.storage: dict[str, Any] = {}
        # components.persistent_notification: notification_id -> {"title", "message"}.
        self.notifications: dict[str, dict[str, Any]] = {}
        # helpers.event.async_track_time_interval: [(action, interval)].
        self.time_intervals: list[tuple[Any, Any]] = []

    async def async_add_executor_job(self, target, *args):
        return await asyncio.to_thread(target, *args)

    def async_create_background_task(self, coro: Any, name: str) -> asyncio.Task:
        return asyncio.get_running_loop().create_task(coro, name=name)

    def async_create_task(self, coro: Any, name: str | None = None) -> asyncio.Task:
        return asyncio.get_running_loop().create_task(coro)


class RegistryEntry:
    def __init__(self, entity_id: str, name: str | None = None, platform: str = "demo") -> None:
        self.entity_id = entity_id
        self.name = name
        self.platform = platform


class EntityRegistry:
    def __init__(self) -> None:
        self.entities: dict[str, RegistryEntry] = {}

    def async_get(self, entity_id: str) -> RegistryEntry | None:
        return self.entities.get(entity_id)


def _er_async_get(hass: HomeAssistant) -> EntityRegistry:
    return hass.entity_registry


def async_get_clientsession(hass: HomeAssistant) -> Any:
    return hass.http_session


class ConfigEntry:
    def __init__(
        self,
        entry_id: str,
        data: dict[str, Any],
        unique_id: str | None = None,
        domain: str = "smartbnb",
        options: dict[str, Any] | None = None,
    ) -> None:
        self.entry_id = entry_id
        self.data = data
        self.unique_id = unique_id
        self.domain = domain
        self.options: dict[str, Any] = dict(options or {})
        self.update_listeners: list[Any] = []
        self._on_unload: list[Any] = []

    def add_update_listener(self, listener: Any) -> Any:
        self.update_listeners.append(listener)

        def remove() -> None:
            if listener in self.update_listeners:
                self.update_listeners.remove(listener)

        return remove

    def async_on_unload(self, func: Any) -> None:
        self._on_unload.append(func)


class ConfigEntries:
    def __init__(self) -> None:
        self.entries: list[ConfigEntry] = []
        self.async_reload = mock.AsyncMock(return_value=True)

    def async_entries(self, domain: str | None = None) -> list[ConfigEntry]:
        return [e for e in self.entries if domain is None or e.domain == domain]


class ConfigFlow:
    """The parts of ``homeassistant.config_entries.ConfigFlow`` the integration uses."""

    domain: str = ""
    VERSION = 1

    def __init_subclass__(cls, domain: str | None = None, **kwargs: Any) -> None:
        super().__init_subclass__(**kwargs)
        if domain is not None:
            cls.domain = domain

    def __init__(self) -> None:
        self.hass: HomeAssistant | None = None
        self.unique_id: str | None = None
        self.context: dict[str, Any] = {"source": "user"}

    async def async_set_unique_id(self, unique_id: str | None = None, *, raise_on_progress: bool = True) -> None:
        self.unique_id = unique_id
        self.context["unique_id"] = unique_id

    def _abort_if_unique_id_configured(self, updates: dict[str, Any] | None = None, reload_on_update: bool = True) -> None:
        if self.unique_id is None:
            return
        for entry in self.hass.config_entries.async_entries(self.domain):
            if entry.unique_id == self.unique_id:
                if updates:
                    entry.data = {**entry.data, **updates}
                raise AbortFlow("already_configured")

    def async_show_form(self, *, step_id: str, data_schema: Any = None, errors: dict[str, str] | None = None, **kwargs: Any) -> dict[str, Any]:
        return {"type": "form", "step_id": step_id, "data_schema": data_schema, "errors": errors or {}, **kwargs}

    def async_create_entry(self, *, title: str, data: dict[str, Any], **kwargs: Any) -> dict[str, Any]:
        return {"type": "create_entry", "title": title, "data": data, **kwargs}

    def async_abort(self, *, reason: str, **kwargs: Any) -> dict[str, Any]:
        return {"type": "abort", "reason": reason, **kwargs}


class OptionsFlow:
    """The parts of ``homeassistant.config_entries.OptionsFlow`` the integration uses."""

    def __init__(self) -> None:
        self.hass: HomeAssistant | None = None

    def async_show_form(self, *, step_id: str, data_schema: Any = None, errors: dict[str, str] | None = None, **kwargs: Any) -> dict[str, Any]:
        return {"type": "form", "step_id": step_id, "data_schema": data_schema, "errors": errors or {}, **kwargs}

    def async_create_entry(self, *, title: str = "", data: dict[str, Any], **kwargs: Any) -> dict[str, Any]:
        return {"type": "create_entry", "title": title, "data": data, **kwargs}

    def async_abort(self, *, reason: str, **kwargs: Any) -> dict[str, Any]:
        return {"type": "abort", "reason": reason, **kwargs}


async def run_flow_step(flow: ConfigFlow | OptionsFlow, step: str, user_input: dict[str, Any] | None) -> dict[str, Any]:
    """Run a step the way Home Assistant's FlowManager does: AbortFlow becomes an abort result."""
    try:
        return await getattr(flow, f"async_step_{step}")(user_input)
    except AbortFlow as err:
        return {"type": "abort", "reason": err.reason}


# --------------------------------------------------------------------------
# homeassistant.helpers.selector
# --------------------------------------------------------------------------
class EntitySelectorConfig(dict):
    """A TypedDict in Home Assistant; called with keyword arguments."""


class EntitySelector:
    """Validates like Home Assistant's: entity ids, limited to ``domain``, a list when ``multiple``."""

    def __init__(self, config: dict[str, Any] | None = None) -> None:
        self.config = dict(config or {})

    @property
    def domains(self) -> list[str]:
        domain = self.config.get("domain", [])
        return [domain] if isinstance(domain, str) else list(domain)

    def _one(self, value: Any) -> str:
        if not isinstance(value, str) or "." not in value:
            raise Invalid(f"Entity {value!r} is neither a valid entity ID nor a valid UUID")
        if self.domains and value.split(".", 1)[0] not in self.domains:
            raise Invalid(f"Entity {value} belongs to domain {value.split('.', 1)[0]}, expected {self.domains}")
        return value

    def __call__(self, value: Any) -> Any:
        if self.config.get("multiple"):
            if not isinstance(value, list):
                raise Invalid("Value should be a list")
            return [self._one(item) for item in value]
        return self._one(value)


class NumberSelectorMode(str, enum.Enum):
    BOX = "box"
    SLIDER = "slider"


class NumberSelectorConfig(dict):
    pass


class NumberSelector:
    """Like Home Assistant's: coerces to float and enforces min/max."""

    def __init__(self, config: dict[str, Any] | None = None) -> None:
        self.config = dict(config or {})

    def __call__(self, value: Any) -> float:
        try:
            number = float(value)
        except (TypeError, ValueError) as err:
            raise Invalid(f"expected a number, got {value!r}") from err
        if "min" in self.config and number < self.config["min"]:
            raise Invalid(f"Value {number} is too small")
        if "max" in self.config and number > self.config["max"]:
            raise Invalid(f"Value {number} is too large")
        return number


# --------------------------------------------------------------------------
# homeassistant.helpers.storage / helpers.event / persistent_notification
# --------------------------------------------------------------------------
class Store:
    """Saves into ``hass.storage[key]``; loads a copy back, or None when nothing was saved."""

    def __init__(self, hass: HomeAssistant, version: int, key: str, private: bool = False, **kwargs: Any) -> None:
        self.hass = hass
        self.version = version
        self.key = key
        self.private = private

    async def async_load(self) -> Any:
        return copy.deepcopy(self.hass.storage.get(self.key))

    async def async_save(self, data: Any) -> None:
        import json

        json.dumps(data)  # must be JSON-serialisable, like the real Store
        self.hass.storage[self.key] = copy.deepcopy(data)

    async def async_remove(self) -> None:
        self.hass.storage.pop(self.key, None)


def async_track_state_change_event(hass: HomeAssistant, entity_ids: Any, action: Any) -> Any:
    listener = ({entity_ids} if isinstance(entity_ids, str) else set(entity_ids), action)
    hass.states.listeners.append(listener)

    def remove() -> None:
        if listener in hass.states.listeners:
            hass.states.listeners.remove(listener)

    return remove


def async_track_time_interval(hass: HomeAssistant, action: Any, interval: Any, **kwargs: Any) -> Any:
    entry = (action, interval)
    hass.time_intervals.append(entry)

    def remove() -> None:
        if entry in hass.time_intervals:
            hass.time_intervals.remove(entry)

    return remove


def async_call_later(hass: HomeAssistant, delay: float, action: Any) -> Any:
    import datetime as _dt

    handle = asyncio.get_running_loop().call_later(delay, lambda: action(_dt.datetime.now(_dt.timezone.utc)))
    return handle.cancel


def _pn_async_create(hass: HomeAssistant, message: str, title: str | None = None, notification_id: str | None = None) -> None:
    hass.notifications[notification_id or f"auto_{len(hass.notifications)}"] = {"title": title, "message": message}


def _pn_async_dismiss(hass: HomeAssistant, notification_id: str) -> None:
    hass.notifications.pop(notification_id, None)


# --------------------------------------------------------------------------
# Installation
# --------------------------------------------------------------------------
aiohttp = _module(
    "aiohttp",
    ClientError=ClientError,
    ClientResponseError=ClientResponseError,
    ClientConnectionError=ClientConnectionError,
    ClientTimeout=ClientTimeout,
    ClientSession=ClientSession,
    ClientWebSocketResponse=ClientWebSocketResponse,
    WSMsgType=WSMsgType,
    WSMessage=WSMessage,
)
voluptuous = _module("voluptuous", Schema=Schema, Required=Required, Optional=Optional, Invalid=Invalid, UNDEFINED=UNDEFINED)
fake_jsonschema = _module("jsonschema", Draft7Validator=Draft7Validator, ValidationError=ValidationError)

_ha = _module("homeassistant")
_ha.__path__ = []  # mark as package
_ha_core = _module("homeassistant.core", HomeAssistant=HomeAssistant, State=State, Event=Event, callback=lambda func: func)
_ha_exceptions = _module("homeassistant.exceptions", HomeAssistantError=HomeAssistantError)
_ha_flow = _module("homeassistant.data_entry_flow", AbortFlow=AbortFlow, FlowError=FlowError, FlowResult=dict)
_ha_config_entries = _module(
    "homeassistant.config_entries",
    ConfigEntry=ConfigEntry,
    ConfigFlow=ConfigFlow,
    OptionsFlow=OptionsFlow,
    FlowResult=dict,
    ConfigFlowResult=dict,
)
_ha_helpers = _module("homeassistant.helpers")
_ha_helpers.__path__ = []
_ha_er = _module("homeassistant.helpers.entity_registry", async_get=_er_async_get, EntityRegistry=EntityRegistry, RegistryEntry=RegistryEntry)
_ha_aiohttp_client = _module("homeassistant.helpers.aiohttp_client", async_get_clientsession=async_get_clientsession)
_ha_selector = _module(
    "homeassistant.helpers.selector",
    EntitySelector=EntitySelector,
    EntitySelectorConfig=EntitySelectorConfig,
    NumberSelector=NumberSelector,
    NumberSelectorConfig=NumberSelectorConfig,
    NumberSelectorMode=NumberSelectorMode,
)
_ha_storage = _module("homeassistant.helpers.storage", Store=Store)
_ha_event = _module(
    "homeassistant.helpers.event",
    async_track_state_change_event=async_track_state_change_event,
    async_track_time_interval=async_track_time_interval,
    async_call_later=async_call_later,
)
_ha_components = _module("homeassistant.components")
_ha_components.__path__ = []
_ha_pn = _module("homeassistant.components.persistent_notification", async_create=_pn_async_create, async_dismiss=_pn_async_dismiss)
_ha_components.persistent_notification = _ha_pn
_ha.components = _ha_components
_ha_helpers.selector = _ha_selector
_ha_helpers.storage = _ha_storage
_ha_helpers.event = _ha_event
_ha.core = _ha_core
_ha.config_entries = _ha_config_entries
_ha.data_entry_flow = _ha_flow
_ha.exceptions = _ha_exceptions
_ha.helpers = _ha_helpers
_ha_helpers.entity_registry = _ha_er
_ha_helpers.aiohttp_client = _ha_aiohttp_client

FAKE_MODULES = {
    "aiohttp": aiohttp,
    "voluptuous": voluptuous,
    "homeassistant": _ha,
    "homeassistant.core": _ha_core,
    "homeassistant.exceptions": _ha_exceptions,
    "homeassistant.data_entry_flow": _ha_flow,
    "homeassistant.config_entries": _ha_config_entries,
    "homeassistant.helpers": _ha_helpers,
    "homeassistant.helpers.entity_registry": _ha_er,
    "homeassistant.helpers.aiohttp_client": _ha_aiohttp_client,
    "homeassistant.helpers.selector": _ha_selector,
    "homeassistant.helpers.storage": _ha_storage,
    "homeassistant.helpers.event": _ha_event,
    "homeassistant.components": _ha_components,
    "homeassistant.components.persistent_notification": _ha_pn,
}

USING_REAL_JSONSCHEMA = False


def install() -> None:
    """Put the fake modules into sys.modules (idempotent)."""
    global USING_REAL_JSONSCHEMA
    sys.modules.update(FAKE_MODULES)
    if "jsonschema" not in sys.modules:
        try:
            importlib.import_module("jsonschema")
            USING_REAL_JSONSCHEMA = True
        except ImportError:
            sys.modules["jsonschema"] = fake_jsonschema


def load_integration() -> types.ModuleType:
    """Install fakes and import the integration as the package ``smartbnb``."""
    install()
    # The bridge logs every rejected message and reconnect; keep test output readable.
    logging.getLogger("smartbnb").setLevel(logging.CRITICAL)
    if str(INTEGRATIONS_ROOT) not in sys.path:
        sys.path.insert(0, str(INTEGRATIONS_ROOT))
    return importlib.import_module("smartbnb")


# --------------------------------------------------------------------------
# WebSocket test double
# --------------------------------------------------------------------------
class FakeWebSocket:
    """An aiohttp-style client WebSocket fed from a queue.

    ``push_text``/``push`` queue inbound frames; ``close_from_server`` ends the
    ``async for`` loop. Outbound frames land in ``sent`` (decoded JSON).
    """

    _CLOSE = object()

    def __init__(self, *, initial_whitelist: bool = True) -> None:
        self.initial_whitelist = initial_whitelist
        self.inbound: asyncio.Queue[Any] = asyncio.Queue()
        self.sent: list[Any] = []
        self.sent_event = asyncio.Event()
        self.closed = False
        self.close_code: int | None = None

    async def send_str(self, data: str) -> None:
        import json

        self.sent.append(json.loads(data))
        self.sent_event.set()

    def push_text(self, text: str) -> None:
        self.inbound.put_nowait(WSMessage(WSMsgType.TEXT, text))

    def push(self, message: Any) -> None:
        import json

        self.push_text(json.dumps(message))

    def push_frame(self, msg_type: WSMsgType, data: Any) -> None:
        self.inbound.put_nowait(WSMessage(msg_type, data))

    def close_from_server(self, code: int = 1000) -> None:
        self.close_code = code
        self.inbound.put_nowait(self._CLOSE)

    async def close(self) -> None:
        self.closed = True
        self.close_from_server(1000)

    def __aiter__(self) -> "FakeWebSocket":
        return self

    async def __anext__(self) -> WSMessage:
        item = await self.inbound.get()
        if item is self._CLOSE:
            self.closed = True
            raise StopAsyncIteration
        return item

    async def __aenter__(self) -> "FakeWebSocket":
        return self

    async def __aexit__(self, *exc: Any) -> None:
        self.closed = True

    async def wait_for_sent(self, count: int, timeout: float = 1.0) -> list[Any]:
        async def _wait() -> None:
            while len(self.sent) < count:
                self.sent_event.clear()
                await self.sent_event.wait()

        await asyncio.wait_for(_wait(), timeout)
        return self.sent


class FakeClientSession:
    """Records ws_connect calls; each call pops the next scripted outcome.

    Outcomes are FakeWebSocket instances or exceptions to raise.
    """

    instances: list["FakeClientSession"] = []

    def __init__(self, outcomes: list[Any], connect_log: list[dict[str, Any]]) -> None:
        self._outcomes = outcomes
        self._log = connect_log
        self.closed = False
        FakeClientSession.instances.append(self)

    def ws_connect(self, url: str, **kwargs: Any) -> Any:
        self._log.append({"url": url, **kwargs})
        if not self._outcomes:
            # Nothing scripted: behave like an unreachable server.
            raise ClientConnectionError("no more scripted connections")
        outcome = self._outcomes.pop(0)
        if isinstance(outcome, BaseException):
            raise outcome
        if outcome.initial_whitelist:
            # Both the original and Go servers send this on every connection.
            outcome.push({"type": "set_whitelist", "payload": []})
        return outcome

    async def close(self) -> None:
        self.closed = True

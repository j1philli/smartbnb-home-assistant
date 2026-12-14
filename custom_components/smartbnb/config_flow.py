"""Config flow for SmartBNB bridge."""

from __future__ import annotations

import logging
from typing import Any

import aiohttp
import voluptuous as vol
from homeassistant import config_entries
from homeassistant.core import HomeAssistant, callback
from homeassistant.data_entry_flow import AbortFlow
from homeassistant.helpers import selector
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .const import (
    ALLOWED_DOMAINS,
    CONF_ALLOW_LOCKS,
    CONF_BRIDGE_TOKEN,
    CONF_CLOUD_URL,
    CONF_GUEST_ENTITIES,
    CONF_KEYPAD_LOCKS,
    CONF_KEYPAD_SLOT,
    CONF_LISTING_ID,
    CONF_LISTING_NAME,
    CONF_REPORT_ERRORS,
    DEFAULT_ALLOW_LOCKS,
    DEFAULT_CLOUD_URL,
    DEFAULT_KEYPAD_SLOT,
    DEFAULT_REPORT_ERRORS,
    DOMAIN,
    LOCK_DOMAIN,
    MAX_KEYPAD_SLOT,
    MIN_KEYPAD_SLOT,
)

_LOGGER = logging.getLogger(__name__)


def _shareable_domains(allow_locks: bool) -> list[str]:
    return sorted(ALLOWED_DOMAINS | {LOCK_DOMAIN}) if allow_locks else sorted(ALLOWED_DOMAINS)


def _only_domains(entity_ids: Any, domains: list[str]) -> list[str]:
    """Drop anything outside `domains`, e.g. locks picked earlier when locks are now off."""
    if not isinstance(entity_ids, list):
        return []
    return [e for e in entity_ids if isinstance(e, str) and e.split(".", 1)[0] in domains]


def _guest_entities_selector(allow_locks: bool) -> selector.EntitySelector:
    return selector.EntitySelector(
        selector.EntitySelectorConfig(domain=_shareable_domains(allow_locks), multiple=True)
    )


class SmartbnbConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    """Handle SmartBNB bridge pairing."""

    VERSION = 1

    def __init__(self) -> None:
        super().__init__()
        self._paired: dict[str, Any] | None = None
        self._title: str = "SmartBNB bridge"

    @staticmethod
    @callback
    def async_get_options_flow(
        config_entry: config_entries.ConfigEntry,
    ) -> config_entries.OptionsFlow:
        """Create the options flow for this config entry."""
        return SmartbnbOptionsFlow(config_entry)

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.FlowResult:
        errors: dict[str, str] = {}

        if user_input is not None:
            cloud_url = user_input[CONF_CLOUD_URL].rstrip("/")
            pairing_code = user_input["pairing_code"].strip()

            try:
                session = async_get_clientsession(self.hass)
                async with session.post(
                    f"{cloud_url}/api/bridge/pair",
                    json={"pairing_code": pairing_code},
                    timeout=aiohttp.ClientTimeout(total=20),
                ) as response:
                    if response.status == 400:
                        errors["base"] = "invalid_pairing_code"
                    elif response.status >= 500:
                        errors["base"] = "cannot_connect"
                    else:
                        response.raise_for_status()
                        payload = await response.json()

                if not errors:
                    await self.async_set_unique_id(payload["listingId"])
                    # Pairing rotates the bridge token even for an existing home.
                    # Our entry update listener reloads it, retaining the host's picks.
                    self._abort_if_unique_id_configured(
                        updates={CONF_CLOUD_URL: cloud_url, CONF_BRIDGE_TOKEN: payload["bridgeToken"]},
                        reload_on_update=False,
                    )

                    # Pairing consumed the one-time code. The optional title
                    # lookup must never send this host back to code entry.
                    self._paired = {
                        CONF_CLOUD_URL: cloud_url,
                        CONF_BRIDGE_TOKEN: payload["bridgeToken"],
                        CONF_LISTING_ID: payload["listingId"],
                        CONF_LISTING_NAME: payload["listingId"],
                    }
            except AbortFlow:
                raise
            except (aiohttp.ClientError, TimeoutError) as err:
                _LOGGER.exception("Pairing failed: %s", err)
                errors["base"] = "cannot_connect"
            except Exception:
                _LOGGER.exception("Unexpected pairing failure")
                errors["base"] = "unknown"

            if not errors and self._paired is not None:
                name = await self._fetch_listing_name(cloud_url, self._paired[CONF_BRIDGE_TOKEN], session)
                if name:
                    self._title = name
                    self._paired[CONF_LISTING_NAME] = name
                return await self.async_step_devices()

        return self.async_show_form(
            step_id="user",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_CLOUD_URL, default=DEFAULT_CLOUD_URL): str,
                    vol.Required("pairing_code"): str,
                }
            ),
            errors=errors,
        )

    async def async_step_devices(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.FlowResult:
        """Pick the devices SmartBNB may see and control. Locks can be added later in the options."""
        if self._paired is None:
            return await self.async_step_user()
        domains = _shareable_domains(False)
        if user_input is not None:
            return self.async_create_entry(
                title=self._title,
                data=self._paired,
                options={
                    CONF_GUEST_ENTITIES: _only_domains(user_input.get(CONF_GUEST_ENTITIES, []), domains),
                },
            )

        return self.async_show_form(
            step_id="devices",
            data_schema=vol.Schema(
                {
                    vol.Optional(CONF_GUEST_ENTITIES, default=[]): _guest_entities_selector(False),
                }
            ),
        )

    async def _fetch_listing_name(
        self, cloud_url: str, bridge_token: str, session: aiohttp.ClientSession
    ) -> str | None:
        try:
            async with session.get(
                f"{cloud_url}/api/bridge/config",
                headers={"Authorization": f"Bearer {bridge_token}"},
                timeout=aiohttp.ClientTimeout(total=3),
            ) as response:
                if response.status != 200:
                    return None
                payload = await response.json()
        except (aiohttp.ClientError, TimeoutError, ValueError):
            return None
        name = payload.get("listing_name") if isinstance(payload, dict) else None
        return name.strip() if isinstance(name, str) else None


class SmartbnbOptionsFlow(config_entries.OptionsFlow):
    """Handle SmartBNB bridge options.

    Two steps, so the device picker can offer locks as soon as the host turns locks on.
    """

    def __init__(self, config_entry: config_entries.ConfigEntry) -> None:
        super().__init__()
        self._config_entry = config_entry
        self._options: dict[str, Any] = {}

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.FlowResult:
        """Manage SmartBNB bridge options."""
        if user_input is not None:
            self._options = {
                CONF_ALLOW_LOCKS: bool(user_input.get(CONF_ALLOW_LOCKS, DEFAULT_ALLOW_LOCKS)),
                CONF_REPORT_ERRORS: bool(user_input.get(CONF_REPORT_ERRORS, DEFAULT_REPORT_ERRORS)),
            }
            return await self.async_step_devices()

        options = self._config_entry.options
        return self.async_show_form(
            step_id="init",
            data_schema=vol.Schema(
                {
                    vol.Optional(
                        CONF_ALLOW_LOCKS,
                        default=options.get(CONF_ALLOW_LOCKS, DEFAULT_ALLOW_LOCKS) is True,
                    ): bool,
                    vol.Optional(
                        CONF_REPORT_ERRORS,
                        default=options.get(CONF_REPORT_ERRORS, DEFAULT_REPORT_ERRORS) is True,
                    ): bool,
                }
            ),
        )

    async def async_step_devices(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.FlowResult:
        """Pick shared devices, and with locks on, the locks that get a keypad code for each stay."""
        allow_locks = self._options.get(CONF_ALLOW_LOCKS, DEFAULT_ALLOW_LOCKS) is True
        domains = _shareable_domains(allow_locks)
        options = self._config_entry.options

        if user_input is not None:
            data = {
                **self._options,
                CONF_GUEST_ENTITIES: _only_domains(user_input.get(CONF_GUEST_ENTITIES, []), domains),
                # Turning locks off also stops keypad codes.
                CONF_KEYPAD_LOCKS: (
                    _only_domains(user_input.get(CONF_KEYPAD_LOCKS, []), [LOCK_DOMAIN]) if allow_locks else []
                ),
                CONF_KEYPAD_SLOT: DEFAULT_KEYPAD_SLOT,
            }
            if allow_locks:
                slot = user_input.get(CONF_KEYPAD_SLOT, DEFAULT_KEYPAD_SLOT)
                data[CONF_KEYPAD_SLOT] = min(MAX_KEYPAD_SLOT, max(MIN_KEYPAD_SLOT, int(slot)))
            elif isinstance(options.get(CONF_KEYPAD_SLOT), int):
                data[CONF_KEYPAD_SLOT] = options[CONF_KEYPAD_SLOT]
            return self.async_create_entry(title="", data=data)

        fields: dict[Any, Any] = {
            vol.Optional(
                CONF_GUEST_ENTITIES,
                default=_only_domains(options.get(CONF_GUEST_ENTITIES, []), domains),
            ): _guest_entities_selector(allow_locks),
        }
        if allow_locks:
            fields[
                vol.Optional(
                    CONF_KEYPAD_LOCKS,
                    default=_only_domains(options.get(CONF_KEYPAD_LOCKS, []), [LOCK_DOMAIN]),
                )
            ] = selector.EntitySelector(selector.EntitySelectorConfig(domain=LOCK_DOMAIN, multiple=True))
            fields[
                vol.Optional(
                    CONF_KEYPAD_SLOT,
                    default=options.get(CONF_KEYPAD_SLOT, DEFAULT_KEYPAD_SLOT),
                )
            ] = selector.NumberSelector(
                selector.NumberSelectorConfig(
                    min=MIN_KEYPAD_SLOT,
                    max=MAX_KEYPAD_SLOT,
                    step=1,
                    mode=selector.NumberSelectorMode.BOX,
                )
            )
        return self.async_show_form(step_id="devices", data_schema=vol.Schema(fields))

"""Mensa Schule – Guthaben, Speiseplan und Bestellstatus aus dem WebMenü-Portal; Bestellen/Abbestellen."""

from __future__ import annotations

import voluptuous as vol

from homeassistant.config_entries import ConfigEntry, ConfigEntryState
from homeassistant.const import CONF_PASSWORD, CONF_USERNAME, Platform
from homeassistant.core import HomeAssistant, ServiceCall, ServiceResponse, SupportsResponse
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.aiohttp_client import async_create_clientsession
from homeassistant.helpers.typing import ConfigType
from homeassistant.util import dt as dt_util

from .api import MensaClient, MensaError, MensaOrderError
from .const import DOMAIN
from .coordinator import MensaCoordinator

PLATFORMS = [Platform.SENSOR, Platform.BINARY_SENSOR]
CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)

SERVICE_ORDER = "order_meal"
SERVICE_CANCEL = "cancel_meal"
ATTR_ENTRY = "config_entry_id"
ATTR_DATE = "date"
ATTR_MENU = "menu"

ORDER_SCHEMA = vol.Schema(
    {
        vol.Required(ATTR_DATE): cv.date,
        vol.Optional(ATTR_MENU): vol.All(cv.string, vol.Length(min=1)),
        vol.Optional(ATTR_ENTRY): cv.string,
    }
)
CANCEL_SCHEMA = vol.Schema(
    {
        vol.Required(ATTR_DATE): cv.date,
        vol.Optional(ATTR_ENTRY): cv.string,
    }
)

MensaConfigEntry = ConfigEntry[MensaCoordinator]


def _coordinator(hass: HomeAssistant, call: ServiceCall) -> MensaCoordinator:
    entries = [
        e
        for e in hass.config_entries.async_entries(DOMAIN)
        if e.state is ConfigEntryState.LOADED
        and (ATTR_ENTRY not in call.data or e.entry_id == call.data[ATTR_ENTRY])
    ]
    if not entries:
        raise ServiceValidationError("Keine geladene Mensa-Schule-Integration gefunden")
    if len(entries) > 1:
        raise ServiceValidationError(
            "Mehrere Mensa-Konten eingerichtet, bitte config_entry_id angeben"
        )
    return entries[0].runtime_data


async def _async_change(hass: HomeAssistant, call: ServiceCall, menu: str | None, cancel: bool):
    coordinator = _coordinator(hass, call)
    day = call.data[ATTR_DATE]
    try:
        item = await coordinator.client.async_set_order(
            day, None if cancel else (menu or ""), dt_util.now().date()
        )
    except MensaOrderError as err:
        raise ServiceValidationError(str(err)) from err
    except MensaError as err:
        raise HomeAssistantError(f"Mensa-Portal: {err}") from err
    finally:
        await coordinator.async_request_refresh()
    return {
        "date": day.isoformat(),
        "ordered": item is not None,
        "menu": item.group if item else None,
        "meal": item.name if item else None,
    }


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Aktionen registrieren (einmal je Home Assistant, nicht je Konto)."""

    async def order(call: ServiceCall) -> ServiceResponse:
        return await _async_change(hass, call, call.data.get(ATTR_MENU), cancel=False)

    async def cancel(call: ServiceCall) -> ServiceResponse:
        return await _async_change(hass, call, None, cancel=True)

    hass.services.async_register(
        DOMAIN, SERVICE_ORDER, order, schema=ORDER_SCHEMA, supports_response=SupportsResponse.OPTIONAL
    )
    hass.services.async_register(
        DOMAIN, SERVICE_CANCEL, cancel, schema=CANCEL_SCHEMA, supports_response=SupportsResponse.OPTIONAL
    )
    return True


async def async_setup_entry(hass: HomeAssistant, entry: MensaConfigEntry) -> bool:
    # Eigene Session mit eigenem Cookie-Jar, damit die Anmeldung erhalten bleibt
    session = async_create_clientsession(hass)
    client = MensaClient(session, entry.data[CONF_USERNAME], entry.data[CONF_PASSWORD])
    coordinator = MensaCoordinator(hass, entry, client)
    await coordinator.async_config_entry_first_refresh()
    entry.runtime_data = coordinator
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    return True


async def async_unload_entry(hass: HomeAssistant, entry: MensaConfigEntry) -> bool:
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)

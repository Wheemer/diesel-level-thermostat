"""Diagnostics for the Diesel Level Thermostat."""

from __future__ import annotations

from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant

from .climate import DieselLevelThermostat


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: ConfigEntry
) -> dict[str, Any]:
    """Return thermostat diagnostics, including while the climate entity is unavailable."""
    thermostat = getattr(entry, "runtime_data", None)
    payload: dict[str, Any] = {
        "entry": {
            "title": entry.title,
            "data": dict(entry.data),
            "options": dict(entry.options),
        }
    }
    if isinstance(thermostat, DieselLevelThermostat):
        payload["thermostat"] = thermostat.diagnostics_snapshot()
        payload["available"] = thermostat.available
        payload["hvac_mode"] = thermostat.hvac_mode
    return payload

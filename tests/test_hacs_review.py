"""Cover the HACS review fixes for capabilities, restore data, and setup text."""

import json
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

from homeassistant.components.climate import HVACMode

from tests.test_climate import controller, entity

ROOT = Path(__file__).resolve().parents[1]
COMPONENT = ROOT / "custom_components/diesel_level_thermostat"
OPTIONS_TEXT = (
    "Heating stops at the target and restarts this many degrees below it. "
    "Default 0.5°C means a 19°C target stops at 19°C and restarts at 18.5°C."
)


def test_setup_telemetry_hysteresis_text_matches_options():
    for name in ("strings.json", "translations/en.json"):
        data = json.loads((COMPONENT / name).read_text(encoding="utf-8"))
        telemetry = data["config"]["step"]["telemetry"]["data_description"][
            "temperature_hysteresis"
        ]
        options = data["options"]["step"]["init"]["data_description"]["temperature_hysteresis"]
        assert telemetry == OPTIONS_TEXT
        assert options == OPTIONS_TEXT


def test_capability_attributes_exclude_live_diagnostics():
    thermostat, _ = controller()
    attributes = thermostat.capability_attributes
    for key in (
        "heating_cycle",
        "power_on_pending",
        "unavailable_reason",
        "source_states",
        "source_candidate_states",
    ):
        assert key not in attributes


async def test_restore_uses_extra_data_when_last_state_is_unavailable():
    thermostat, _ = controller()
    thermostat._hvac_mode = HVACMode.OFF
    thermostat._shutdown_pending = True
    thermostat._power_on_pending = False
    thermostat._target_temperature = 21
    saved = thermostat.extra_restore_state_data
    restored, _ = controller()
    restored.async_get_last_state = AsyncMock(return_value=entity("unavailable"))
    restored.async_get_last_extra_data = AsyncMock(return_value=saved)
    restored.async_on_remove = MagicMock()
    restored.hass.states._states["switch.heater_power"] = entity("on")
    restored.hass.states._states["fan.heater_level"] = entity("unavailable")
    with (
        patch(
            "custom_components.diesel_level_thermostat.climate.source_device_id",
            return_value=None,
        ),
        patch(
            "custom_components.diesel_level_thermostat.climate.source_telemetry_entity_ids",
            return_value=(),
        ),
        patch(
            "custom_components.diesel_level_thermostat.climate.async_track_state_change_event",
            return_value=lambda: None,
        ),
    ):
        await restored.async_added_to_hass()
    assert restored.hvac_mode == HVACMode.OFF
    assert restored._shutdown_pending
    assert restored._target_temperature == 21

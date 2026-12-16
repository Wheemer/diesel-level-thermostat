"""Manual levels retain normal demand switching and source protections."""

import pytest

from tests.test_climate import controller, entity
from tests.test_hysteresis import calls, room

pytest_plugins = ("tests.test_available_level_backend",)


@pytest.mark.parametrize("level", [1, 3, 8])
async def test_manual_level_retains_selected_level_and_stops_at_target(level):
    h, services = controller()
    h.config["automatic_level_control"] = False
    h.hass.states._states["fan.heater_level"] = entity("on", percentage=level * 10)
    h._restart_at_minimum = True
    room(h, 10)
    await h._async_control()
    assert calls(services) == [("switch", "turn_on")]
    assert not h._restart_at_minimum
    h.hass.states._states["switch.heater_power"] = entity("on")
    services.async_call.reset_mock()
    room(h, 20)
    await h._async_control()
    assert calls(services) == [("switch", "turn_off")]


async def test_manual_level_obeys_burnoff_guard(source):
    h, services, _ = source
    h.config["automatic_level_control"] = False
    h.hass.states._states["binary_sensor.burnoff"] = entity("on")
    await h._async_control()
    services.async_call.assert_not_awaited()


async def test_manual_level_uses_number_backend_without_writing_it(source):
    h, services, _ = source
    h.config["automatic_level_control"] = False
    await h._async_control()
    assert calls(services) == [("switch", "turn_on")]


@pytest.mark.parametrize("enabled", [False, True])
def test_options_show_saved_automatic_level_control(enabled):
    from custom_components.diesel_level_thermostat.config_flow import options_schema

    schema = options_schema("sensor.room_temperature", automatic_level_control=enabled)
    marker = next(key for key in schema.schema if str(key) == "automatic_level_control")
    assert marker.default() is enabled


def test_existing_entries_default_to_automatic_level_control():
    from custom_components.diesel_level_thermostat.config_flow import options_schema

    marker = next(
        key
        for key in options_schema("sensor.room_temperature").schema
        if str(key) == "automatic_level_control"
    )
    assert marker.default() is True

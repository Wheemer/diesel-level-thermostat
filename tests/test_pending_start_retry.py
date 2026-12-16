"""Retry an unconfirmed start only from later standby feedback."""

from datetime import UTC, datetime, timedelta

import pytest

from tests.test_climate import controller, entity


@pytest.mark.parametrize(
    "step,fresh,retry",
    [
        ("Standby", True, True),
        ("Standby", False, False),
        ("Ignition", True, False),
        ("Cooldown", True, False),
        ("unavailable", True, False),
    ],
)
async def test_pending_start_retry_requires_later_standby(step, fresh, retry):
    h, services = controller()
    h.config["automatic_level_control"] = False
    h._power_on_pending = True
    finished = datetime.now(UTC)
    h._start_request_finished_at = finished
    report = finished + timedelta(seconds=1 if fresh else -1)
    power = h.hass.states._states["switch.heater_power"]
    power.last_reported = report
    status = entity(step)
    status.last_reported = report
    h._source_telemetry = ("sensor.heater_running_step",)
    h.hass.states._states["sensor.heater_running_step"] = status
    await h._async_control()
    on_calls = [
        call
        for call in services.async_call.await_args_list
        if call.args[:2] == ("switch", "turn_on")
    ]
    assert len(on_calls) == int(retry)
    if retry:
        services.async_call.reset_mock()
        # No new telemetry after this request has completed.
        power.last_reported = finished
        status.last_reported = finished
        await h._async_control()
        services.async_call.assert_not_awaited()


async def test_in_flight_request_cannot_authorize_retry():
    h, _ = controller()
    h._power_on_in_flight = True
    h._start_request_finished_at = datetime.now(UTC) - timedelta(seconds=5)
    assert h._fresh_standby_after_start() is False


async def test_home_assistant_shutdown_does_not_send_heater_commands():
    h, services = controller()
    h.hass.is_stopping = True
    h.hass.states._states["switch.heater_power"] = entity("on")
    h.hass.states._states["sensor.room_temperature"] = entity("unavailable")
    await h._async_control()
    services.async_call.assert_not_awaited()
    await h._call_source("switch", "turn_off", "switch.heater_power")
    services.async_call.assert_not_awaited()


@pytest.mark.parametrize(
    "powered,temperature,start,stop",
    [
        (False, 18.8, False, False),
        (False, 18.5, True, False),
        (True, 18.8, False, False),
        (True, 19.0, False, True),
    ],
)
async def test_restored_cycle_uses_physical_state_and_cold_tolerance(
    powered, temperature, start, stop
):
    h, services = controller()
    h.config["automatic_level_control"] = False
    h.config["temperature_hysteresis"] = 0.5
    h._target_temperature = 19
    h._heating_cycle = True
    h._restore_cycle_pending = True
    h.hass.states._states["switch.heater_power"] = entity("on" if powered else "off")
    h.hass.states._states["sensor.room_temperature"] = entity(
        str(temperature), unit_of_measurement="°C"
    )
    await h._async_control()
    calls = [call.args[:2] for call in services.async_call.await_args_list]
    assert (("switch", "turn_on") in calls) is start
    assert (("switch", "turn_off") in calls) is stop


async def test_initial_startup_does_not_shut_down_heater_before_feedback_loads():
    h, services = controller()
    h.hass.is_running = False
    h.hass.states._states["switch.heater_power"] = entity("on")
    h.hass.states._states["sensor.room_temperature"] = entity("unavailable")
    await h._async_control()
    services.async_call.assert_not_awaited()


async def test_repeated_off_waits_for_new_power_report():
    h, services = controller()
    power = entity("on")
    power.last_reported = datetime.now(UTC)
    h.hass.states._states["switch.heater_power"] = power
    await h._turn_source_off("target reached")
    await h._turn_source_off("duplicate source event")
    assert services.async_call.await_count == 1
    power.last_reported = h._shutdown_request_finished_at + timedelta(seconds=1)
    await h._turn_source_off("later power report still on")
    assert services.async_call.await_count == 2

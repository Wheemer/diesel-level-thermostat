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

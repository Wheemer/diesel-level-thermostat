"""Standby must finish old cancellation without silencing later panel starts."""

import asyncio
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant.components.climate import HVACMode

from tests.test_available_level_backend import source as source  # noqa: F401
from tests.test_climate import controller, entity


def pending_shutdown():
    h, services = controller()
    h._hvac_mode = HVACMode.OFF
    h._shutdown_pending = True
    h._power_on_pending = True
    h._shutdown_confirmation_after = datetime.now(UTC) - timedelta(seconds=5)
    h._start_request_finished_at = h._shutdown_confirmation_after - timedelta(seconds=1)
    h._source_telemetry = ("sensor.heater_running_step",)
    step = entity("Standby")
    step.last_changed = datetime.now(UTC)
    h.hass.states._states["sensor.heater_running_step"] = step
    return h, services


async def test_confirmed_standby_finishes_cancel_and_preserves_later_panel_start():
    h, services = pending_shutdown()
    await h._async_control()
    assert not h._shutdown_pending
    assert not h._power_on_pending
    assert h._shutdown_confirmation_after is None
    services.async_call.assert_not_awaited()
    h.hass.states._states["switch.heater_power"] = entity("on")
    await h._async_control()
    services.async_call.assert_not_awaited()


@pytest.mark.parametrize(
    "case",
    [
        "cooldown",
        "ignition",
        "unknown",
        "unavailable",
        "missing",
        "stale",
        "liveness_only",
        "restored_step",
        "restored_power",
        "power_on",
        "start_in_flight",
        "stop_in_flight",
        "standby_before_start_finished",
    ],
)
async def test_unconfirmed_standby_never_discards_cancellation(case):
    h, services = pending_shutdown()
    states = h.hass.states._states
    step = states["sensor.heater_running_step"]
    if case in ("cooldown", "ignition", "unknown", "unavailable"):
        step.state = case.capitalize() if case in ("cooldown", "ignition") else case
    elif case == "missing":
        del states["sensor.heater_running_step"]
    elif case in ("stale", "liveness_only"):
        step.last_changed = h._shutdown_confirmation_after - timedelta(seconds=1)
        if case == "liveness_only":
            step.last_reported = datetime.now(UTC)
            step.last_updated = datetime.now(UTC)
    elif case == "restored_step":
        step.attributes["restored"] = True
    elif case == "restored_power":
        states["switch.heater_power"].attributes["restored"] = True
    elif case == "power_on":
        states["switch.heater_power"] = entity("on")
    elif case == "start_in_flight":
        h._power_on_in_flight = True
    elif case == "stop_in_flight":
        h._power_off_in_flight = True
    elif case == "standby_before_start_finished":
        h._start_request_finished_at = step.last_changed + timedelta(seconds=1)
    h._clear_shutdown_after_standby()
    assert h._shutdown_pending
    assert h._power_on_pending
    services.async_call.assert_not_awaited()


@pytest.mark.parametrize("guard", ["on", "unknown", "unavailable", "missing", "disabled"])
async def test_standby_cannot_discard_burnoff_owned_shutdown(source, guard):
    h, services, rows = source
    states = h.hass.states._states
    h._hvac_mode = HVACMode.OFF
    h._shutdown_pending = h._power_on_pending = True
    h._shutdown_confirmation_after = datetime.now(UTC) - timedelta(seconds=5)
    h._source_telemetry = ("sensor.heater_running_step",)
    step = entity("Standby")
    step.last_changed = datetime.now(UTC)
    states["sensor.heater_running_step"] = step
    if guard == "missing":
        del states["binary_sensor.burnoff"]
    elif guard == "disabled":
        rows["binary_sensor.burnoff"].disabled_by = "user"
    else:
        states["binary_sensor.burnoff"] = entity(guard)
    await h._async_control()
    assert h._shutdown_pending
    assert h._power_on_pending
    services.async_call.assert_not_awaited()
    rows["binary_sensor.burnoff"].disabled_by = None
    states["binary_sensor.burnoff"] = entity("off")
    await h._async_control()
    assert not h._shutdown_pending
    services.async_call.assert_not_awaited()


async def test_standby_callback_clears_before_manual_on_can_race():
    h, services = pending_shutdown()
    h.hass.async_create_task = asyncio.create_task
    h._async_source_changed(None)
    assert not h._shutdown_pending
    h.hass.states._states["switch.heater_power"] = entity("on")
    await h._event_task
    services.async_call.assert_not_awaited()


async def test_stop_in_flight_is_visible_and_cleared_on_failure():
    h, services = controller()
    h.hass.states._states["switch.heater_power"] = entity("on")
    started, release = asyncio.Event(), asyncio.Event()

    async def stop(*args, **kwargs):
        assert h.extra_state_attributes["shutdown_in_progress"] is True
        started.set()
        await release.wait()
        raise RuntimeError("test cancellation path")

    services.async_call.side_effect = stop
    task = asyncio.create_task(h.async_turn_off())
    await started.wait()
    assert h._power_off_in_flight
    release.set()
    with pytest.raises(RuntimeError):
        await task
    assert not h._power_off_in_flight
    assert h._shutdown_pending


async def test_restored_shutdown_boundary_retains_later_standby_confirmation():
    h, services = pending_shutdown()
    saved = h.extra_state_attributes
    restored, restored_services = controller()
    restored.async_get_last_state = AsyncMock(return_value=entity("off", **saved))
    restored.async_get_last_extra_data = AsyncMock(return_value=None)
    restored.async_on_remove = MagicMock()
    restored._source_telemetry = h._source_telemetry
    restored.hass.states._states.update(h.hass.states._states)
    with (
        patch(
            "custom_components.diesel_level_thermostat.climate.source_device_id", return_value=None
        ),
        patch(
            "custom_components.diesel_level_thermostat.climate.source_telemetry_entity_ids",
            return_value=h._source_telemetry,
        ),
        patch("custom_components.diesel_level_thermostat.climate.async_track_state_change_event"),
    ):
        await restored.async_added_to_hass()
    assert not restored._shutdown_pending
    assert not restored._power_on_pending
    restored_services.async_call.assert_not_awaited()
    services.async_call.assert_not_awaited()


async def test_cancelled_shutdown_clears_inflight_marker_without_losing_retry():
    h, services = controller()
    h.hass.states._states["switch.heater_power"] = entity("on")
    entered = asyncio.Event()

    async def stop(*args, **kwargs):
        entered.set()
        await asyncio.Event().wait()

    services.async_call.side_effect = stop
    task = asyncio.create_task(h.async_turn_off())
    await entered.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert not h._power_off_in_flight
    assert h._shutdown_pending


async def test_standby_report_during_stop_is_applied_after_service_finishes():
    h, services = pending_shutdown()
    h.hass.states._states["sensor.heater_running_step"].last_changed = (
        h._shutdown_confirmation_after - timedelta(seconds=1)
    )
    h._shutdown_pending = False
    h._hvac_mode = HVACMode.HEAT
    h._power_on_pending = True
    h.hass.states._states["switch.heater_power"] = entity("on")

    async def stop(*args, **kwargs):
        assert h._power_off_in_flight
        h.hass.states._states["switch.heater_power"] = entity("off")
        step = entity("Standby")
        step.last_changed = datetime.now(UTC)
        h.hass.states._states["sensor.heater_running_step"] = step
        h._clear_shutdown_after_standby()
        assert h._shutdown_pending

    services.async_call.side_effect = stop
    await h.async_turn_off()
    assert not h._power_off_in_flight
    assert not h._shutdown_pending
    assert not h._power_on_pending

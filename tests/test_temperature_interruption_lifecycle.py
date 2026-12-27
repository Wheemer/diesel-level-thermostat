"""Exercise temperature-loss deadlines with real source guards and lifecycle races."""

import asyncio
from datetime import UTC, datetime, timedelta

import pytest
from homeassistant.components.climate import HVACMode

from tests.test_climate import controller, entity
from tests.test_temperature_interruption import clock as clock

pytest_plugins = ("tests.test_available_level_backend",)


@pytest.mark.parametrize("backend", ["number", "fan"])
@pytest.mark.parametrize("automatic", [False, True])
@pytest.mark.parametrize("guard", ["on", "unavailable", "unknown"])
async def test_loss_deadline_cannot_bypass_real_burnoff_guard(
    source, clock, backend, automatic, guard
):
    h, services, _ = source
    now, handles = clock
    h.hass.async_create_task = asyncio.create_task
    h.config["automatic_level_control"] = automatic
    states = h.hass.states._states
    states["switch.heater_power"] = entity("on")
    if backend == "fan":
        states["number.level"] = entity("unavailable")
        states["fan.heater_level"] = entity("on", percentage=10, percentage_step=10)
    await h._async_control()
    services.async_call.reset_mock()
    states["sensor.room_temperature"] = entity("unavailable")
    await h._async_control()
    states["binary_sensor.burnoff"] = entity(guard)
    now[0] += 30
    handles[0][1]()
    await h._event_task
    services.async_call.assert_not_awaited()
    assert h._shutdown_pending
    assert h._shutdown_block_reason == "source_burnoff_active_or_unavailable"
    states["binary_sensor.burnoff"] = entity("off")
    await h._async_control()
    services.async_call.assert_awaited_once_with(
        "switch", "turn_off", {"entity_id": "switch.heater_power"}, blocking=True
    )


@pytest.mark.parametrize("temperature,start", [(18.8, False), (18.5, True), (19.0, False)])
async def test_startup_recovery_uses_cold_tolerance_not_saved_heating_cycle(
    clock, temperature, start
):
    h, services = controller()
    h.config["automatic_level_control"] = False
    h.config["temperature_hysteresis"] = 0.5
    h._target_temperature = 19
    h._heating_cycle = True
    h._restore_cycle_pending = True
    h.hass.states._states["sensor.room_temperature"] = entity("unavailable")
    await h._async_control()
    services.async_call.assert_not_awaited()
    h.hass.states._states["sensor.room_temperature"] = entity(
        str(temperature), unit_of_measurement="°C"
    )
    await h._async_control()
    calls = [c.args[:2] for c in services.async_call.await_args_list]
    assert (("switch", "turn_on") in calls) is start
    assert ("switch", "turn_off") not in calls


async def test_deadline_during_pending_start_cancels_late_ignition(clock):
    now, handles = clock
    h, services = controller()
    h.config["automatic_level_control"] = False
    h.hass.async_create_task = asyncio.create_task
    started, release = asyncio.Event(), asyncio.Event()

    async def call(domain, service, data, blocking):
        if service == "turn_on":
            started.set()
            await release.wait()
            h.hass.states._states["switch.heater_power"] = entity("on")
        elif service == "turn_off":
            h.hass.states._states["switch.heater_power"] = entity("off")

    services.async_call.side_effect = call
    task = asyncio.create_task(h._async_control())
    await started.wait()
    h.hass.states._states["sensor.room_temperature"] = entity("unknown")
    h._async_source_changed(None)
    now[0] += 30
    handles[0][1]()
    release.set()
    await task
    await h._event_task
    assert [c.args[:2] for c in services.async_call.await_args_list] == [
        ("switch", "turn_on"),
        ("switch", "turn_off"),
    ]
    assert not h._power_off_in_flight


async def test_shutdown_cancellation_retains_intent_after_loss_deadline(clock):
    now, _ = clock
    h, services = controller()
    h.config["automatic_level_control"] = False
    h.hass.states._states["switch.heater_power"] = entity("on")
    await h._async_control()
    services.async_call.reset_mock()
    h.hass.states._states["sensor.room_temperature"] = entity("unknown")
    await h._async_control()
    now[0] += 30
    entered = asyncio.Event()

    async def call(*args, **kwargs):
        entered.set()
        await asyncio.Future()

    services.async_call.side_effect = call
    task = asyncio.create_task(h._async_control())
    await entered.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert h._shutdown_pending
    assert not h._power_off_in_flight
    services.async_call.side_effect = None
    await h._async_control()
    assert services.async_call.await_count == 2


async def test_confirmed_standby_finishes_loss_shutdown_then_allows_fresh_start(clock):
    now, _ = clock
    h, services = controller()
    h.config["automatic_level_control"] = False
    h.hass.states._states["switch.heater_power"] = entity("on")
    await h._async_control()
    h.hass.states._states["sensor.room_temperature"] = entity("unknown")
    await h._async_control()
    now[0] += 30
    await h._async_control()
    assert h._shutdown_pending
    h.hass.states._states["switch.heater_power"] = entity("off")
    standby = entity("Standby")
    standby.last_changed = datetime.now(UTC) + timedelta(seconds=1)
    h.hass.states._states["sensor.heater_running_step"] = standby
    h._source_telemetry = ("sensor.heater_running_step",)
    await h._async_control()
    assert not h._shutdown_pending
    assert not h._power_on_pending
    services.async_call.reset_mock()
    h.hass.states._states["sensor.room_temperature"] = entity("18", unit_of_measurement="°C")
    await h._async_control()
    assert [c.args[:2] for c in services.async_call.await_args_list] == [("switch", "turn_on")]
    assert h._hvac_mode == HVACMode.HEAT

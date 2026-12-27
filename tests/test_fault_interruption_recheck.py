"""Pre-release recheck of fault-loss shutdown ordering and cancellation."""

import asyncio
from datetime import UTC, datetime

import pytest
from homeassistant.components.climate import HVACMode

from tests.test_climate import controller, entity
from tests.test_fault_interruption import healthy, lose
from tests.test_temperature_interruption import clock as clock


@pytest.mark.parametrize("value", ["bad", "on", "restored_on"])
async def test_real_or_invalid_fault_ends_grace_before_deadline(clock, value):
    h, services = await healthy()
    lose(h, "unavailable")
    await h._async_control()
    if value == "restored_on":
        h.hass.states._states["binary_sensor.fault"] = entity("on", restored=True)
    else:
        lose(h, value)
    await h._async_control()
    services.async_call.assert_awaited_once_with(
        "switch", "turn_off", {"entity_id": "switch.heater_power"}, blocking=True
    )
    assert h._fault_loss_deadline is None
    assert not h._fault_feedback_healthy


async def test_unknown_unavailable_and_removed_reports_share_one_deadline(clock):
    now, handles = clock
    h, services = await healthy()
    for timestamp, value in [(100, "unknown"), (110, "unavailable"), (120, None)]:
        now[0] = timestamp
        lose(h, value)
        await h._async_control()
    assert len(handles) == 1
    assert h._fault_loss_deadline == 130
    services.async_call.assert_not_awaited()
    now[0] = 130
    await h._async_control()
    assert services.async_call.await_args.args[:2] == ("switch", "turn_off")


@pytest.mark.parametrize("fault_first", [False, True])
async def test_same_instant_room_and_fault_expiry_do_not_duplicate_off(clock, fault_first):
    now, handles = clock
    h, services = await healthy()
    h.hass.async_create_task = asyncio.create_task
    power = h.hass.states._states["switch.heater_power"]
    power.last_reported = datetime.now(UTC)
    lose(h, "unavailable")
    h.hass.states._states["sensor.room_temperature"] = entity("unknown")
    h._async_source_changed(None)
    await h._event_task
    now[0] += 30
    callbacks = list(handles)
    if fault_first:
        callbacks.reverse()
    for _, callback, _ in callbacks:
        callback()
    await h._event_task
    services.async_call.assert_awaited_once_with(
        "switch", "turn_off", {"entity_id": "switch.heater_power"}, blocking=True
    )


async def test_recovery_cancels_fault_timer_before_queued_callback(clock):
    now, handles = clock
    h, services = await healthy()
    h.hass.async_create_task = asyncio.create_task
    lose(h, "unavailable")
    await h._async_control()
    now[0] += 30
    h.hass.states._states["binary_sensor.fault"] = entity("off")
    h._async_source_changed(None)
    handles[0][1]()
    await h._event_task
    services.async_call.assert_not_awaited()
    assert h._fault_loss_deadline is None


@pytest.mark.parametrize("real_fault", [False, True])
async def test_fault_during_startup_await_uses_current_feedback(clock, real_fault):
    now, handles = clock
    h, services = controller()
    h.config.update(automatic_level_control=False, fault_sensor="binary_sensor.fault")
    h.hass.states._states["binary_sensor.fault"] = entity("off")
    h.hass.async_create_task = asyncio.create_task
    entered, release = asyncio.Event(), asyncio.Event()

    async def call(domain, action, data, blocking):
        if action == "turn_on":
            entered.set()
            await release.wait()
            h.hass.states._states["switch.heater_power"] = entity("on")
        elif action == "turn_off":
            h.hass.states._states["switch.heater_power"] = entity("off")

    services.async_call.side_effect = call
    task = asyncio.create_task(h._async_control())
    await entered.wait()
    lose(h, "on" if real_fault else "unavailable")
    h._async_source_changed(None)
    release.set()
    await task
    await h._event_task
    calls = [c.args[:2] for c in services.async_call.await_args_list]
    assert calls.count(("switch", "turn_on")) == 1
    assert calls.count(("switch", "turn_off")) == int(real_fault)
    if not real_fault:
        now[0] += 30
        handles[0][1]()
        await h._event_task
        assert services.async_call.await_args.args[:2] == ("switch", "turn_off")


async def test_explicit_off_waiting_for_start_keeps_cancellation_intent(clock):
    _, handles = clock
    h, services = controller()
    h.config.update(automatic_level_control=False, fault_sensor="binary_sensor.fault")
    h.hass.states._states["binary_sensor.fault"] = entity("off")
    entered, release = asyncio.Event(), asyncio.Event()

    async def call(domain, action, data, blocking):
        if action == "turn_on":
            entered.set()
            await release.wait()
            h.hass.states._states["switch.heater_power"] = entity("on")
        elif action == "turn_off":
            h.hass.states._states["switch.heater_power"] = entity("off")

    services.async_call.side_effect = call
    start = asyncio.create_task(h._async_control())
    await entered.wait()
    lose(h, "unavailable")
    h._fault_feedback_requires_shutdown()
    off = asyncio.create_task(h.async_turn_off())
    await asyncio.sleep(0)
    assert h._hvac_mode == HVACMode.OFF
    handles[0][2].cancel.assert_called_once()
    release.set()
    await asyncio.gather(start, off)
    assert [c.args[:2] for c in services.async_call.await_args_list] == [
        ("switch", "turn_on"),
        ("switch", "turn_off"),
    ]
    assert not h._shutdown_pending


async def test_removal_while_control_waits_on_lock_cannot_dispatch_after_deadline(clock):
    now, handles = clock
    h, services = await healthy()
    h.hass.async_create_task = asyncio.create_task
    lose(h, "unknown")
    await h._async_control()
    await h._control_lock.acquire()
    now[0] += 30
    handles[0][1]()
    await asyncio.sleep(0)
    try:
        await h.async_will_remove_from_hass()
    finally:
        h._control_lock.release()
    assert h._event_task.cancelled()
    services.async_call.assert_not_awaited()


@pytest.mark.parametrize("native_mode", ["Temperature Mode", "Ventilation"])
async def test_native_mode_takeover_is_not_overridden_by_loss_deadline(clock, native_mode):
    now, handles = clock
    h, services = await healthy()
    h.hass.async_create_task = asyncio.create_task
    lose(h, "unavailable")
    await h._async_control()
    h.hass.states._states["select.heater_mode"] = entity(native_mode)
    now[0] += 30
    handles[0][1]()
    await h._event_task
    services.async_call.assert_not_awaited()


async def test_complete_entity_removal_burst_does_not_send_off_during_grace(clock):
    h, services = await healthy()
    h.hass.async_create_task = asyncio.create_task
    states = h.hass.states._states
    saved = dict(states)
    for name in [
        "binary_sensor.fault",
        "sensor.room_temperature",
        "switch.heater_power",
        "fan.heater_level",
        "select.heater_mode",
    ]:
        states.pop(name)
        h._async_source_changed(None)
    await h._event_task
    services.async_call.assert_not_awaited()
    for name in [
        "sensor.room_temperature",
        "binary_sensor.fault",
        "select.heater_mode",
        "fan.heater_level",
        "switch.heater_power",
    ]:
        states[name] = saved[name]
        h._async_source_changed(None)
    await h._event_task
    services.async_call.assert_not_awaited()
    assert not h._shutdown_pending

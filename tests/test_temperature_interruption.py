"""Transient room-feedback loss must not create a shutdown/start cycle."""

import asyncio
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from homeassistant.components.climate import HVACMode

from custom_components.diesel_level_thermostat import climate as source
from tests.test_climate import controller, entity


@pytest.fixture
def clock(monkeypatch):
    now = [100.0]
    handles = []

    def later(delay, callback):
        handle = MagicMock()
        handles.append((delay, callback, handle))
        return handle

    loop = SimpleNamespace(time=lambda: now[0], call_later=later)
    proxy = MagicMock(wraps=asyncio)
    proxy.get_running_loop.return_value = loop
    monkeypatch.setattr(source, "asyncio", proxy)
    return now, handles


async def running():
    h, services = controller()
    h.config["automatic_level_control"] = False
    h.hass.states._states["switch.heater_power"] = entity("on")
    await h._async_control()
    services.async_call.reset_mock()
    return h, services


@pytest.mark.parametrize("missing", ["unavailable", "unknown", None])
@pytest.mark.parametrize("seconds", [0.67, 3.4, 29.9])
async def test_brief_loss_holds_operation_without_commands(clock, missing, seconds):
    now, handles = clock
    h, services = await running()
    if missing is None:
        del h.hass.states._states["sensor.room_temperature"]
    else:
        h.hass.states._states["sensor.room_temperature"] = entity(missing)
    await h._async_control()
    deadline = h._room_loss_deadline
    now[0] += seconds
    await h._async_control()
    assert h.current_temperature is None
    assert h._room_loss_deadline == deadline
    assert len(handles) == 1
    services.async_call.assert_not_awaited()
    assert not h._shutdown_pending
    h.hass.states._states["sensor.room_temperature"] = entity("18", unit_of_measurement="°C")
    await h._async_control()
    services.async_call.assert_not_awaited()
    assert h._room_loss_deadline is None
    handles[0][2].cancel.assert_called_once()


async def test_deadline_runs_shutdown_without_further_sensor_events(clock):
    now, handles = clock
    h, services = await running()
    h.hass.async_create_task = asyncio.create_task
    h.hass.states._states["sensor.room_temperature"] = entity("unavailable")
    await h._async_control()
    assert handles[0][0] == 30
    now[0] += 30
    handles[0][1]()
    await h._event_task
    services.async_call.assert_awaited_once_with(
        "switch", "turn_off", {"entity_id": "switch.heater_power"}, blocking=True
    )


async def test_repeated_missing_reports_do_not_extend_deadline(clock):
    now, handles = clock
    h, services = await running()
    h.hass.states._states["sensor.room_temperature"] = entity("unavailable")
    await h._async_control()
    for second in (5, 15, 29):
        now[0] = 100 + second
        await h._async_control()
    assert len(handles) == 1
    now[0] = 130
    await h._async_control()
    assert services.async_call.await_args.args[:2] == ("switch", "turn_off")


async def test_stale_timer_after_recovery_cannot_send_off(clock):
    now, handles = clock
    h, services = await running()
    h.hass.async_create_task = asyncio.create_task
    h.hass.states._states["sensor.room_temperature"] = entity("unknown")
    await h._async_control()
    h.hass.states._states["sensor.room_temperature"] = entity("18", unit_of_measurement="°C")
    await h._async_control()
    now[0] += 30
    handles[0][1]()
    assert h._event_task is None
    services.async_call.assert_not_awaited()


@pytest.mark.parametrize("bad", ["nan", "inf", "bad"])
async def test_malformed_feedback_still_shuts_down_immediately(clock, bad):
    h, services = await running()
    h.hass.states._states["sensor.room_temperature"] = entity(bad)
    await h._async_control()
    assert services.async_call.await_args.args[:2] == ("switch", "turn_off")


async def test_never_starts_from_missing_feedback_even_with_prior_reading(clock):
    h, services = await running()
    h.hass.states._states["switch.heater_power"] = entity("off")
    h.hass.states._states["sensor.room_temperature"] = entity("unknown")
    await h._async_control()
    services.async_call.assert_not_awaited()


async def test_fault_during_grace_still_requests_immediate_shutdown(clock):
    h, services = await running()
    h.hass.states._states["sensor.room_temperature"] = entity("unknown")
    await h._async_control()
    h.config["fault_sensor"] = "binary_sensor.fault"
    h.hass.states._states["binary_sensor.fault"] = entity("on")
    await h._async_control()
    assert services.async_call.await_args.args[:2] == ("switch", "turn_off")


async def test_explicit_off_during_grace_is_immediate(clock):
    _, handles = clock
    h, services = await running()
    h.hass.states._states["sensor.room_temperature"] = entity("unknown")
    await h._async_control()
    await h.async_turn_off()
    assert services.async_call.await_args.args[:2] == ("switch", "turn_off")
    handles[0][2].cancel.assert_called_once()


async def test_expired_loss_preserves_burnoff_guard_then_retries(clock):
    now, _ = clock
    h, services = await running()
    h.hass.states._states["sensor.room_temperature"] = entity("unavailable")
    await h._async_control()
    now[0] += 30
    with patch.object(h, "_burnoff_blocked", return_value=True):
        await h._async_control()
    services.async_call.assert_not_awaited()
    assert h._shutdown_pending
    await h._async_control()
    assert services.async_call.await_args.args[:2] == ("switch", "turn_off")


async def test_recovery_at_target_stops_without_waiting_for_deadline(clock):
    h, services = await running()
    h.hass.states._states["sensor.room_temperature"] = entity("unavailable")
    await h._async_control()
    h.hass.states._states["sensor.room_temperature"] = entity("20", unit_of_measurement="°C")
    await h._async_control()
    assert services.async_call.await_args.args[:2] == ("switch", "turn_off")


async def test_removal_cancels_deadline_and_late_callback_is_inert(clock):
    now, handles = clock
    h, services = await running()
    h.hass.states._states["sensor.room_temperature"] = entity("unavailable")
    await h._async_control()
    await h.async_will_remove_from_hass()
    handles[0][2].cancel.assert_called_once()
    now[0] += 30
    handles[0][1]()
    services.async_call.assert_not_awaited()


async def test_loss_during_level_write_does_not_start_or_stop(clock):
    h, services = controller()
    h.hass.states._states["switch.heater_power"] = entity("on")

    async def change(*args, **kwargs):
        h.hass.states._states["sensor.room_temperature"] = entity("unavailable")

    services.async_call.side_effect = change
    await h._async_control()
    assert [c.args[:2] for c in services.async_call.await_args_list] == [("fan", "set_percentage")]
    assert h._room_loss_deadline is not None


async def test_loss_during_start_does_not_send_off_until_deadline(clock):
    h, services = controller()
    h.config["automatic_level_control"] = False

    async def change(*args, **kwargs):
        h.hass.states._states["sensor.room_temperature"] = entity("unavailable")

    services.async_call.side_effect = change
    await h._async_control()
    assert [c.args[:2] for c in services.async_call.await_args_list] == [("switch", "turn_on")]
    assert h._room_loss_deadline is not None


async def test_old_timer_cannot_replace_new_interruption_deadline(clock):
    now, handles = clock
    h, services = await running()
    h.hass.states._states["sensor.room_temperature"] = entity("unknown")
    await h._async_control()
    h.hass.states._states["sensor.room_temperature"] = entity("18", unit_of_measurement="°C")
    await h._async_control()
    now[0] += 5
    h.hass.states._states["sensor.room_temperature"] = entity("unavailable")
    await h._async_control()
    new_handle = h._room_loss_handle
    handles[0][1]()
    assert h._room_loss_handle is new_handle
    assert h._room_loss_deadline == 135
    services.async_call.assert_not_awaited()
    h._cancel_room_loss_check()


async def test_missing_feedback_at_startup_without_valid_history_still_stops(clock):
    _, handles = clock
    h, services = controller()
    h.hass.states._states["switch.heater_power"] = entity("on")
    h.hass.states._states["sensor.room_temperature"] = entity("unknown")
    await h._async_control()
    assert services.async_call.await_args.args[:2] == ("switch", "turn_off")
    assert not handles


async def test_restored_reading_does_not_qualify_for_grace(clock):
    _, handles = clock
    h, services = controller()
    h.config["automatic_level_control"] = False
    h.hass.states._states["switch.heater_power"] = entity("on")
    h.hass.states._states["sensor.room_temperature"] = entity(
        "18", unit_of_measurement="°C", restored=True
    )
    await h._async_control()
    h.hass.states._states["sensor.room_temperature"] = entity("unknown")
    await h._async_control()
    assert services.async_call.await_args.args[:2] == ("switch", "turn_off")
    assert not handles


async def test_off_thermostat_does_not_arm_temperature_loss_timer(clock):
    _, handles = clock
    h, services = await running()
    h._hvac_mode = HVACMode.OFF
    h.hass.states._states["sensor.room_temperature"] = entity("unavailable")
    await h._async_control()
    assert not handles
    services.async_call.assert_not_awaited()


async def test_stopping_home_assistant_makes_deadline_inert(clock):
    now, handles = clock
    h, services = await running()
    h.hass.states._states["sensor.room_temperature"] = entity("unavailable")
    await h._async_control()
    h.hass.is_stopping = True
    now[0] += 30
    handles[0][1]()
    services.async_call.assert_not_awaited()


async def test_reported_brief_group_loss_does_not_send_off():
    h, services = await running()
    h.hass.states._states["sensor.room_temperature"] = entity("unavailable")
    try:
        await h._async_control()
        services.async_call.assert_not_awaited()
    finally:
        if hasattr(h, "_cancel_room_loss_check"):
            h._cancel_room_loss_check()


async def test_actual_event_loop_deadline_executes_shutdown(monkeypatch):
    monkeypatch.setattr(source, "_TEMPERATURE_LOSS_GRACE_SECONDS", 0.01)
    h, services = await running()
    h.hass.async_create_task = asyncio.create_task
    h.hass.states._states["sensor.room_temperature"] = entity("unavailable")
    await h._async_control()
    for _ in range(50):
        if services.async_call.await_count:
            break
        await asyncio.sleep(0.002)
    assert services.async_call.await_args.args[:2] == ("switch", "turn_off")
    if h._event_task is not None:
        await h._event_task
    h._cancel_room_loss_check()


async def test_early_deadline_callback_keeps_a_final_check_scheduled(clock):
    now, handles = clock
    h, services = await running()
    h.hass.async_create_task = asyncio.create_task
    h.hass.states._states["sensor.room_temperature"] = entity("unavailable")
    await h._async_control()
    now[0] = 129.999
    handles[0][1]()
    if h._event_task is not None:
        await h._event_task
    services.async_call.assert_not_awaited()
    assert len(handles) == 2
    now[0] = 130
    handles[1][1]()
    await h._event_task
    assert services.async_call.await_args.args[:2] == ("switch", "turn_off")


async def test_restored_value_cannot_reset_a_live_temperature_loss_deadline(clock):
    now, _ = clock
    h, services = await running()
    h.hass.states._states["sensor.room_temperature"] = entity("unavailable")
    await h._async_control()
    now[0] = 115
    h.hass.states._states["sensor.room_temperature"] = entity(
        "18", unit_of_measurement="°C", restored=True
    )
    await h._async_control()
    assert h.current_temperature is None
    assert h._room_loss_deadline == 130
    services.async_call.assert_not_awaited()
    now[0] = 130
    await h._async_control()
    assert services.async_call.await_args.args[:2] == ("switch", "turn_off")


async def test_restored_numeric_feedback_never_starts_a_heater(clock):
    h, services = controller()
    h.hass.states._states["sensor.room_temperature"] = entity(
        "18", unit_of_measurement="°C", restored=True
    )
    await h._async_control()
    services.async_call.assert_not_awaited()

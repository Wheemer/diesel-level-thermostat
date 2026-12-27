"""Fault reporting gaps must neither stop healthy heat nor hide real faults."""

import asyncio

import pytest
from homeassistant.components.climate import HVACMode
from homeassistant.exceptions import HomeAssistantError

from custom_components.diesel_level_thermostat import climate as climate_module
from tests.test_climate import controller, entity
from tests.test_temperature_interruption import clock as clock

pytest_plugins = ("tests.test_available_level_backend",)


async def healthy(*, automatic=False):
    h, services = controller()
    h.config["automatic_level_control"] = automatic
    h.config["fault_sensor"] = "binary_sensor.fault"
    h.hass.states._states["binary_sensor.fault"] = entity("off")
    h.hass.states._states["switch.heater_power"] = entity("on")
    await h._async_control()
    services.async_call.reset_mock()
    return h, services


def lose(h, value):
    if value is None:
        h.hass.states._states.pop("binary_sensor.fault", None)
    else:
        h.hass.states._states["binary_sensor.fault"] = entity(value)


@pytest.mark.parametrize("missing", [None, "unknown", "unavailable"])
@pytest.mark.parametrize("seconds", [0.67, 7.2, 29.9])
@pytest.mark.parametrize("automatic", [False, True])
async def test_brief_fault_loss_preserves_operation(clock, missing, seconds, automatic):
    now, handles = clock
    h, services = await healthy(automatic=automatic)
    lose(h, missing)
    await h._async_control()
    now[0] += seconds
    await h._async_control()
    services.async_call.assert_not_awaited()
    assert not h._shutdown_pending
    assert len(handles) == 1
    h.hass.states._states["binary_sensor.fault"] = entity("off")
    await h._async_control()
    assert ("switch", "turn_off") not in [c.args[:2] for c in services.async_call.await_args_list]
    assert h._fault_loss_deadline is None
    handles[0][2].cancel.assert_called_once()


async def test_fault_deadline_fires_without_more_events(clock):
    now, handles = clock
    h, services = await healthy()
    h.hass.async_create_task = asyncio.create_task
    lose(h, None)
    await h._async_control()
    for t in (105, 120, 129):
        now[0] = t
        await h._async_control()
    assert h._fault_loss_deadline == 130
    assert len(handles) == 1
    now[0] = 130
    handles[0][1]()
    await h._event_task
    services.async_call.assert_awaited_once_with(
        "switch", "turn_off", {"entity_id": "switch.heater_power"}, blocking=True
    )


@pytest.mark.parametrize("missing", [None, "unknown", "unavailable"])
async def test_real_fault_immediately_ends_grace(clock, missing):
    h, services = await healthy()
    lose(h, missing)
    await h._async_control()
    h.hass.states._states["binary_sensor.fault"] = entity("on")
    await h._async_control()
    services.async_call.assert_awaited_once_with(
        "switch", "turn_off", {"entity_id": "switch.heater_power"}, blocking=True
    )
    assert not h._fault_feedback_healthy
    assert h._fault_loss_deadline is None
    services.async_call.reset_mock()
    lose(h, missing)
    await h._async_control()
    assert services.async_call.await_args.args[:2] == ("switch", "turn_off")


@pytest.mark.parametrize("missing", [None, "unknown", "unavailable", "bad"])
async def test_no_healthy_history_never_receives_fault_grace(clock, missing):
    _, handles = clock
    h, services = controller()
    h.config["fault_sensor"] = "binary_sensor.fault"
    h.hass.states._states["switch.heater_power"] = entity("on")
    lose(h, missing)
    await h._async_control()
    assert services.async_call.await_args.args[:2] == ("switch", "turn_off")
    assert not handles


@pytest.mark.parametrize("powered", [False, True])
async def test_restored_healthy_value_is_not_live_feedback(clock, powered):
    h, services = controller()
    h.config["fault_sensor"] = "binary_sensor.fault"
    h.hass.states._states["switch.heater_power"] = entity("on" if powered else "off")
    h.hass.states._states["binary_sensor.fault"] = entity("off", restored=True)
    await h._async_control()
    calls = [c.args[:2] for c in services.async_call.await_args_list]
    assert ("switch", "turn_on") not in calls
    assert (("switch", "turn_off") in calls) is powered
    assert not h._fault_feedback_healthy


async def test_restored_value_does_not_reset_existing_fault_deadline(clock):
    now, _ = clock
    h, services = await healthy()
    lose(h, "unavailable")
    await h._async_control()
    now[0] = 115
    h.hass.states._states["binary_sensor.fault"] = entity("off", restored=True)
    await h._async_control()
    assert h._fault_loss_deadline == 130
    services.async_call.assert_not_awaited()
    now[0] = 130
    await h._async_control()
    assert services.async_call.await_args.args[:2] == ("switch", "turn_off")


async def test_no_start_or_level_write_while_fault_feedback_missing(clock):
    h, services = await healthy(automatic=True)
    h.hass.states._states["switch.heater_power"] = entity("off")
    h.hass.states._states["sensor.room_temperature"] = entity("0", unit_of_measurement="°C")
    lose(h, "unavailable")
    await h._async_control()
    services.async_call.assert_not_awaited()


@pytest.mark.parametrize("limit", ["voltage", "overheat", "missing_voltage"])
async def test_other_enabled_safety_limits_still_stop_during_grace(clock, limit):
    h, services = await healthy()
    lose(h, "unknown")
    await h._async_control()
    if limit == "overheat":
        h.config.update(case_temperature="sensor.case", max_case_temperature=100)
        h.hass.states._states["sensor.case"] = entity("120", unit_of_measurement="°C")
    else:
        h.config.update(voltage_sensor="sensor.voltage", min_voltage=11.5)
        if limit == "voltage":
            h.hass.states._states["sensor.voltage"] = entity("10")
    await h._async_control()
    assert services.async_call.await_args.args[:2] == ("switch", "turn_off")


async def test_target_reached_during_fault_gap_still_stops(clock):
    h, services = await healthy()
    lose(h, "unavailable")
    h.hass.states._states["sensor.room_temperature"] = entity("20", unit_of_measurement="°C")
    await h._async_control()
    assert services.async_call.await_args.args[:2] == ("switch", "turn_off")


async def test_explicit_off_still_stops_and_cancels_fault_deadline(clock):
    _, handles = clock
    h, services = await healthy()
    lose(h, "unavailable")
    await h._async_control()
    await h.async_turn_off()
    assert services.async_call.await_args.args[:2] == ("switch", "turn_off")
    handles[0][2].cancel.assert_called_once()


@pytest.mark.parametrize("backend", ["number", "fan"])
@pytest.mark.parametrize("guard", ["on", "unknown", "unavailable"])
@pytest.mark.parametrize("fault", ["on", "unavailable"])
async def test_real_burnoff_guards_cover_fault_and_loss_shutdown(
    source, clock, backend, guard, fault
):
    now, _ = clock
    h, services, _ = source
    h.config.update(fault_sensor="binary_sensor.fault", automatic_level_control=False)
    states = h.hass.states._states
    states["switch.heater_power"] = entity("on")
    states["binary_sensor.fault"] = entity("off")
    if backend == "fan":
        states["number.level"] = entity("unavailable")
        states["fan.heater_level"] = entity("on", percentage=10, percentage_step=10)
    await h._async_control()
    services.async_call.reset_mock()
    states["binary_sensor.burnoff"] = entity(guard)
    states["binary_sensor.fault"] = entity(fault)
    await h._async_control()
    now[0] += 30
    await h._async_control()
    services.async_call.assert_not_awaited()
    assert h._shutdown_pending
    states["binary_sensor.burnoff"] = entity("off")
    await h._async_control()
    assert services.async_call.await_args.args[:2] == ("switch", "turn_off")


@pytest.mark.parametrize("first", ["fault", "room"])
async def test_overlapping_feedback_losses_obey_earliest_deadline(clock, first):
    now, _ = clock
    h, services = await healthy()
    if first == "fault":
        lose(h, "unavailable")
    else:
        h.hass.states._states["sensor.room_temperature"] = entity("unavailable")
    await h._async_control()
    now[0] += 10
    lose(h, "unavailable")
    h.hass.states._states["sensor.room_temperature"] = entity("unavailable")
    await h._async_control()
    services.async_call.assert_not_awaited()
    now[0] = 130
    await h._async_control()
    assert services.async_call.await_args.args[:2] == ("switch", "turn_off")


async def test_stale_callback_cannot_cancel_new_fault_loss(clock):
    now, handles = clock
    h, services = await healthy()
    lose(h, "unavailable")
    await h._async_control()
    h.hass.states._states["binary_sensor.fault"] = entity("off")
    await h._async_control()
    now[0] += 5
    lose(h, "unknown")
    await h._async_control()
    new_handle = h._fault_loss_handle
    handles[0][1]()
    assert h._fault_loss_handle is new_handle
    assert h._fault_loss_deadline == 135
    services.async_call.assert_not_awaited()


async def test_early_fault_callback_reschedules_remaining_time(clock):
    now, handles = clock
    h, services = await healthy()
    h.hass.async_create_task = asyncio.create_task
    lose(h, None)
    await h._async_control()
    now[0] = 129.99
    handles[0][1]()
    assert len(handles) == 2
    services.async_call.assert_not_awaited()
    now[0] = 130
    handles[1][1]()
    await h._event_task
    assert services.async_call.await_args.args[:2] == ("switch", "turn_off")


@pytest.mark.parametrize("stopping", [False, True])
async def test_removal_or_ha_shutdown_cannot_send_late_off(clock, stopping):
    now, handles = clock
    h, services = await healthy()
    lose(h, None)
    await h._async_control()
    if stopping:
        h.hass.is_stopping = True
    else:
        await h.async_will_remove_from_hass()
        handles[0][2].cancel.assert_called_once()
    now[0] += 30
    handles[0][1]()
    services.async_call.assert_not_awaited()


async def test_loss_after_level_await_does_not_start_or_stop(clock):
    h, services = controller()
    h.config["fault_sensor"] = "binary_sensor.fault"
    h.hass.states._states["binary_sensor.fault"] = entity("off")

    async def call(*args, **kwargs):
        lose(h, "unavailable")

    services.async_call.side_effect = call
    await h._async_control()
    assert [c.args[:2] for c in services.async_call.await_args_list] == [("fan", "set_percentage")]
    assert h._fault_loss_deadline is not None


async def test_real_fault_after_level_await_stops_instead_of_starting(clock):
    h, services = controller()
    h.config["fault_sensor"] = "binary_sensor.fault"
    h.hass.states._states["binary_sensor.fault"] = entity("off")
    h.hass.states._states["switch.heater_power"] = entity("on")

    async def call(domain, action, data, blocking):
        if domain == "fan":
            h.hass.states._states["binary_sensor.fault"] = entity("on")

    services.async_call.side_effect = call
    await h._async_control()
    assert [c.args[:2] for c in services.async_call.await_args_list] == [
        ("fan", "set_percentage"),
        ("switch", "turn_off"),
    ]


async def test_fault_deadline_during_start_cancels_late_ignition(clock):
    now, handles = clock
    h, services = controller()
    h.config.update(fault_sensor="binary_sensor.fault", automatic_level_control=False)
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
    lose(h, "unknown")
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


async def test_cancelled_fault_shutdown_keeps_retry_intent(clock):
    now, _ = clock
    h, services = await healthy()
    lose(h, "unavailable")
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


async def test_failed_fault_shutdown_keeps_retry_intent(clock):
    h, services = await healthy()
    h.hass.states._states["binary_sensor.fault"] = entity("on")
    services.async_call.side_effect = HomeAssistantError("link failed")
    with pytest.raises(HomeAssistantError):
        await h._async_control()
    assert h._shutdown_pending
    assert not h._power_off_in_flight
    services.async_call.side_effect = None
    await h._async_control()
    assert services.async_call.await_count == 2


async def test_actual_fault_loss_timer_calls_normal_control(monkeypatch):
    monkeypatch.setattr(climate_module, "_FAULT_LOSS_GRACE_SECONDS", 0.01)
    h, services = await healthy()
    h.hass.async_create_task = asyncio.create_task
    lose(h, "unavailable")
    await h._async_control()
    for _ in range(100):
        if services.async_call.await_count:
            break
        await asyncio.sleep(0.002)
    assert services.async_call.await_args.args[:2] == ("switch", "turn_off")
    await h._event_task
    h._cancel_fault_loss_check()


async def test_missing_fault_during_off_does_not_arm_a_timer(clock):
    _, handles = clock
    h, services = await healthy()
    h._hvac_mode = HVACMode.OFF
    lose(h, "unavailable")
    await h._async_control()
    assert not handles
    services.async_call.assert_not_awaited()

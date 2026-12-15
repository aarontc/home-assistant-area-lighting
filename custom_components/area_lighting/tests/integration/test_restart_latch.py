"""Lights reporting in while Home Assistant starts must not change the area."""

from __future__ import annotations

import time
from unittest.mock import patch

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.setup import async_setup_component

from custom_components.area_lighting.area_state import ActivationSource, AreaState

PLUG = "light.network_room_overhead_1"
OTHER = "light.network_room_overhead_2"


async def _load_in_daylight(hass: HomeAssistant, cfg: dict, hass_storage=None):
    """Set area_lighting up with a persisted scene, without the started event."""
    assert await async_setup_component(hass, "area_lighting", cfg)
    await hass.async_block_till_done()
    ctrl = hass.data["area_lighting"]["controllers"]["network_room"]
    state = AreaState()
    state.transition_to_scene("daylight", ActivationSource.USER)
    ctrl.load_persisted_state({"area_state": state.to_dict()})
    ctrl._state.last_scene_change_monotonic = time.monotonic() - 60
    return ctrl


async def _report(hass: HomeAssistant, *states: str) -> None:
    for state in states:
        hass.states.async_set(PLUG, state, {"brightness": 180} if state == "on" else {})
        await hass.async_block_till_done()


async def _start(hass: HomeAssistant) -> None:
    hass.bus.async_fire("homeassistant_started")
    await hass.async_block_till_done()


@pytest.mark.integration
async def test_light_reporting_on_before_started_keeps_scene(
    hass: HomeAssistant, helper_entities, network_room_config
) -> None:
    hass.states.async_set(OTHER, "on", {"brightness": 180})
    ctrl = await _load_in_daylight(hass, network_room_config)
    await _report(hass, "unavailable", "off", "on")
    assert ctrl.current_scene == "daylight"
    await _start(hass)
    assert ctrl.current_scene == "daylight"


@pytest.mark.integration
async def test_manual_change_after_started_still_latches(
    hass: HomeAssistant, helper_entities, network_room_config
) -> None:
    hass.states.async_set(OTHER, "on", {"brightness": 180})
    ctrl = await _load_in_daylight(hass, network_room_config)
    await _start(hass)
    ctrl._state.last_scene_change_monotonic = time.monotonic() - 600
    ctrl._active_scene_targets[PLUG] = {"state": "off", "commanded_at": time.monotonic() - 600}
    await _report(hass, "off", "on")
    assert ctrl.current_scene == "manual"


@pytest.mark.integration
@pytest.mark.parametrize("started_first", [False, True])
async def test_false_off_of_the_only_lit_light_keeps_scene(
    hass: HomeAssistant, helper_entities, network_room_config, started_first
) -> None:
    ctrl = await _load_in_daylight(hass, network_room_config)
    if started_first:
        await _start(hass)
        ctrl._active_scene_targets = {
            k: {**v, "commanded_at": time.monotonic() - 600}
            for k, v in ctrl._active_scene_targets.items()
        }
    await _report(hass, "unavailable", "off")
    # Another dark light's attribute update is not a turn-off either.
    hass.states.async_set(OTHER, "off", {"mode": "normal"})
    await hass.async_block_till_done()
    assert ctrl.current_scene == "daylight"


@pytest.mark.integration
async def test_real_off_still_turns_area_off(
    hass: HomeAssistant, helper_entities, network_room_config
) -> None:
    ctrl = await _load_in_daylight(hass, network_room_config)
    await _report(hass, "unavailable", "off")
    if ctrl._lights_off_recheck_handle is not None:
        ctrl._lights_off_recheck_handle.cancel()
        ctrl._run_lights_off_recheck()
        await hass.async_block_till_done()
    assert ctrl._state.is_off


@pytest.mark.integration
async def test_recovery_outlasts_a_shorter_pending_recheck(
    hass: HomeAssistant, helper_entities, network_room_config
) -> None:
    ctrl = await _load_in_daylight(hass, network_room_config)
    ctrl.recheck_lights_off_at(time.monotonic() + 5)
    await _report(hass, "unavailable", "off")
    assert ctrl._lights_off_recheck_handle.when() - hass.loop.time() > 60


@pytest.mark.integration
async def test_alert_postpones_the_recheck(
    hass: HomeAssistant, helper_entities, network_room_config
) -> None:
    ctrl = await _load_in_daylight(hass, network_room_config)
    await _report(hass, "unavailable", "off")
    ctrl._lights_off_recheck_handle.cancel()
    ctrl._alert_active = True
    ctrl._run_lights_off_recheck()
    ctrl._alert_active = False
    assert ctrl.lights_off_recheck_pending
    assert ctrl.current_scene == "daylight"


@pytest.mark.integration
async def test_reload_reconciles_an_area_an_earlier_reload_left_out(
    hass: HomeAssistant, helper_entities, network_room_config
) -> None:
    ctrl = await _load_in_daylight(hass, network_room_config)
    await _start(hass)
    ctrl.reconciled = False
    with patch(
        "custom_components.area_lighting.async_hass_config_yaml", return_value=network_room_config
    ):
        await hass.services.async_call("area_lighting", "reload", {}, blocking=True)
    assert ctrl.reconciled

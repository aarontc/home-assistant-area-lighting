"""A scene with occupancy_timeout: false keeps the occupancy timer off."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.setup import async_setup_component
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import async_fire_time_changed

from custom_components.area_lighting.area_state import ActivationSource
from custom_components.area_lighting.controller import AreaLightingController

AREA = "media_room"
LIGHT = "light.media_room_overhead"
OCCUPANCY = "binary_sensor.media_room_presence"
HOLD = "christmas_moody"
PAST_TIMEOUT = timedelta(minutes=31)


def _config() -> dict:
    return {
        "area_lighting": {
            "areas": [
                {
                    "id": AREA,
                    "name": "Media Room",
                    "event_handlers": True,
                    "lights": [{"id": LIGHT, "roles": ["dimming"]}],
                    "scenes": [
                        {"id": "daylight", "name": "Daylight"},
                        {"id": HOLD, "name": "Christmas Moody", "occupancy_timeout": False},
                    ],
                    "occupancy_light_sensor_ids": [OCCUPANCY],
                    "occupancy_light_timer_durations": {"off": "00:30:00"},
                }
            ]
        }
    }


async def _setup(hass: HomeAssistant, occupancy: str = "off") -> AreaLightingController:
    hass.states.async_set(LIGHT, "off")
    hass.states.async_set(OCCUPANCY, occupancy)
    assert await async_setup_component(hass, "area_lighting", _config())
    await hass.async_block_till_done()
    hass.bus.async_fire("homeassistant_started")
    await hass.async_block_till_done()
    return hass.data["area_lighting"]["controllers"][AREA]


async def _activate(hass: HomeAssistant, ctrl: AreaLightingController, slug: str) -> None:
    await ctrl._activate_scene(slug, ActivationSource.USER)
    await hass.async_block_till_done()


async def _choose(hass: HomeAssistant, path: str, slug: str) -> None:
    """Pick a scene the way a person does outside the controller."""
    if path == "scene":
        await hass.services.async_call(
            "scene", "turn_on", {"entity_id": f"scene.{AREA}_{slug}"}, blocking=True
        )
    else:
        await hass.services.async_call(
            "select",
            "select_option",
            {"entity_id": f"select.{AREA}_last_scene", "option": slug},
            blocking=True,
        )
    await hass.async_block_till_done()


async def _wait_past_timeout(hass: HomeAssistant) -> None:
    async_fire_time_changed(hass, dt_util.utcnow() + PAST_TIMEOUT)
    await hass.async_block_till_done()


@pytest.mark.integration
async def test_hold_scene_stays_on_past_the_occupancy_timeout(
    hass: HomeAssistant, helper_entities, service_calls
) -> None:
    ctrl = await _setup(hass)

    await _activate(hass, ctrl, HOLD)
    assert not ctrl._occupancy_timer.is_active

    await _wait_past_timeout(hass)
    assert ctrl._state.scene_slug == HOLD


@pytest.mark.integration
async def test_occupancy_clearing_in_hold_scene_does_not_arm_timer(
    hass: HomeAssistant, helper_entities, service_calls
) -> None:
    ctrl = await _setup(hass, occupancy="on")
    await _activate(hass, ctrl, HOLD)

    hass.states.async_set(OCCUPANCY, "off")
    await hass.async_block_till_done()

    assert not ctrl._occupancy_timer.is_active
    await _wait_past_timeout(hass)
    assert ctrl._state.scene_slug == HOLD


@pytest.mark.integration
async def test_leaving_hold_scene_for_a_lit_scene_arms_timer(
    hass: HomeAssistant, helper_entities, service_calls
) -> None:
    ctrl = await _setup(hass)
    await _activate(hass, ctrl, HOLD)

    await _activate(hass, ctrl, "daylight")

    assert ctrl._occupancy_timer.is_active


@pytest.mark.integration
async def test_entering_hold_scene_cancels_running_timer(
    hass: HomeAssistant, helper_entities, service_calls
) -> None:
    ctrl = await _setup(hass)
    await _activate(hass, ctrl, "daylight")
    assert ctrl._occupancy_timer.is_active

    await _activate(hass, ctrl, HOLD)

    assert not ctrl._occupancy_timer.is_active
    await _wait_past_timeout(hass)
    assert ctrl._state.scene_slug == HOLD


@pytest.mark.integration
@pytest.mark.parametrize("path", ["scene", "select"])
async def test_choosing_hold_scene_cancels_running_timer(
    hass: HomeAssistant, helper_entities, service_calls, path: str
) -> None:
    ctrl = await _setup(hass)
    await _activate(hass, ctrl, "daylight")
    assert ctrl._occupancy_timer.is_active

    await _choose(hass, path, HOLD)

    assert ctrl._state.scene_slug == HOLD
    assert not ctrl._occupancy_timer.is_active


@pytest.mark.integration
@pytest.mark.parametrize("path", ["scene", "select"])
async def test_choosing_lit_scene_after_hold_scene_arms_timer(
    hass: HomeAssistant, helper_entities, service_calls, path: str
) -> None:
    ctrl = await _setup(hass)
    await _activate(hass, ctrl, HOLD)

    await _choose(hass, path, "daylight")

    assert ctrl._state.scene_slug == "daylight"
    assert ctrl._occupancy_timer.is_active
    await _wait_past_timeout(hass)
    assert ctrl._state.is_off


@pytest.mark.integration
async def test_occupancy_switches_turning_on_do_not_arm_timer_in_hold_scene(
    hass: HomeAssistant, helper_entities, service_calls
) -> None:
    ctrl = await _setup(hass)
    await _activate(hass, ctrl, HOLD)
    toggles = hass.data["area_lighting"]["global"]

    await toggles.async_set_occupancy_timeout_enabled(False)
    await toggles.async_set_occupancy_timeout_enabled(True)
    await ctrl.async_set_occupancy_timeout_enabled(False)
    await ctrl.async_set_occupancy_timeout_enabled(True)
    await hass.async_block_till_done()

    assert not ctrl._occupancy_timer.is_active


@pytest.mark.integration
async def test_default_scene_still_times_out(
    hass: HomeAssistant, helper_entities, service_calls
) -> None:
    ctrl = await _setup(hass)
    await _activate(hass, ctrl, "daylight")

    await _wait_past_timeout(hass)

    assert ctrl._state.is_off


@pytest.mark.integration
@pytest.mark.parametrize("offset", [timedelta(seconds=-60), timedelta(seconds=300)])
async def test_restored_deadline_does_not_end_hold_scene(
    hass: HomeAssistant, helper_entities, service_calls, offset: timedelta
) -> None:
    ctrl = await _setup(hass)
    ctrl._state.transition_to_scene(HOLD, ActivationSource.USER)
    saved = ctrl.state_dict()
    saved["timer_deadlines"] = {
        "motion_off": None,
        "motion_night_off": None,
        "occupancy_off": (datetime.now(UTC) + offset).isoformat(),
    }

    fresh = AreaLightingController(hass, ctrl.area, ctrl._global_config)
    fresh.load_persisted_state(saved)
    await fresh.restore_timers()
    await hass.async_block_till_done()

    assert not fresh._occupancy_timer.is_active
    assert fresh._state.scene_slug == HOLD
    fresh.shutdown()

"""input_select.ambient_scene set to moody.

Ambience lights the holiday's moody scene where an area has one and leaves
other areas off. A moody scene ambience or a holiday change lit plays the
ambient role; one a person picked does not.
"""

from __future__ import annotations

import asyncio

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.setup import async_setup_component

from custom_components.area_lighting.area_state import ActivationSource
from custom_components.area_lighting.event_handlers import motion_may_light

MOTION_SENSOR = "binary_sensor.network_room_motion_sensor_motion"
ZONE = "input_boolean.lighting_upstairs_ambient"


def _moody(cfg: dict) -> dict:
    scenes = cfg["area_lighting"]["areas"][0]["scenes"]
    scenes.append({"id": "christmas_ambient", "name": "Christmas Ambient"})
    scenes.append({"id": "christmas_moody", "name": "Christmas Moody", "occupancy_timeout": False})
    return cfg


async def _setup(hass: HomeAssistant, cfg: dict):
    assert await async_setup_component(hass, "area_lighting", cfg)
    await hass.async_block_till_done()
    hass.bus.async_fire("homeassistant_started")
    await hass.async_block_till_done()
    return hass.data["area_lighting"]["controllers"]["network_room"]


async def _select(hass: HomeAssistant, entity_id: str, option: str) -> None:
    await hass.services.async_call(
        "input_select", "select_option", {"entity_id": entity_id, "option": option}, blocking=True
    )
    await hass.async_block_till_done()


async def _moody_ambience(hass: HomeAssistant, ctrl, *, holiday: str = "christmas") -> None:
    """Moody mode with the area's zone on, the area left off."""
    await _select(hass, "input_select.ambient_scene", "moody")
    await _select(hass, "input_select.holiday_mode", holiday)
    await ctrl._activate_scene("off_internal", ActivationSource.USER)
    hass.states.async_set(ZONE, "on")
    await hass.async_block_till_done()
    ctrl.ambience_enabled = True


def _owned_by_ambience(ctrl, slug: str = "christmas_moody") -> None:
    assert ctrl._state.scene_slug == slug
    assert ctrl._state.source == ActivationSource.AMBIENCE
    assert ctrl.is_ambient_like
    assert not ctrl.is_occupied


@pytest.mark.integration
async def test_off_lands_in_moody_then_second_off_and_zone_off_turn_it_off(
    hass: HomeAssistant, helper_entities, network_room_config
) -> None:
    ctrl = await _setup(hass, _moody(network_room_config))
    await _moody_ambience(hass, ctrl)
    await ctrl._activate_scene("christmas", ActivationSource.REMOTE)

    await ctrl.lighting_off(ActivationSource.REMOTE)
    _owned_by_ambience(ctrl)
    await ctrl.lighting_off(ActivationSource.REMOTE)
    assert ctrl._state.is_off

    await ctrl._activate_scene("circadian", ActivationSource.REMOTE)
    await ctrl.lighting_off(ActivationSource.REMOTE)
    _owned_by_ambience(ctrl)
    hass.states.async_set(ZONE, "off")
    await hass.async_block_till_done()
    assert ctrl._state.is_off


@pytest.mark.integration
async def test_timer_fade_lands_in_moody_owned_by_ambience(
    hass: HomeAssistant, helper_entities, network_room_config
) -> None:
    ctrl = await _setup(hass, _moody(network_room_config))
    await _moody_ambience(hass, ctrl)
    await ctrl._activate_scene("christmas", ActivationSource.MOTION)
    await ctrl.lighting_off_fade(source=ActivationSource.MOTION)
    _owned_by_ambience(ctrl)


@pytest.mark.integration
async def test_area_without_a_moody_scene_stays_off(
    hass: HomeAssistant, helper_entities, network_room_config
) -> None:
    ctrl = await _setup(hass, network_room_config)
    await _moody_ambience(hass, ctrl)
    assert ctrl._state.is_off

    await ctrl._activate_scene("christmas", ActivationSource.REMOTE)
    await ctrl.lighting_off(ActivationSource.REMOTE)
    assert ctrl._state.is_off


@pytest.mark.integration
async def test_zone_on_lights_moody_and_no_holiday_lights_ambient(
    hass: HomeAssistant, helper_entities, network_room_config
) -> None:
    ctrl = await _setup(hass, _moody(network_room_config))
    await _moody_ambience(hass, ctrl)
    _owned_by_ambience(ctrl)

    hass.states.async_set(ZONE, "off")
    await _select(hass, "input_select.holiday_mode", "none")
    hass.states.async_set(ZONE, "on")
    await hass.async_block_till_done()
    _owned_by_ambience(ctrl, "ambient")


@pytest.mark.integration
async def test_motion_steps_up_from_ambience_moody_but_not_a_persons(
    hass: HomeAssistant, helper_entities, network_room_config
) -> None:
    hass.states.async_set(MOTION_SENSOR, "off")
    ctrl = await _setup(hass, _moody(network_room_config))
    ctrl.motion_light_enabled = True
    await _moody_ambience(hass, ctrl)
    _owned_by_ambience(ctrl)
    assert motion_may_light(hass, ctrl)

    hass.states.async_set(MOTION_SENSOR, "on")
    await hass.async_block_till_done()
    assert ctrl._state.scene_slug == "christmas"
    assert ctrl._state.source == ActivationSource.MOTION

    hass.states.async_set(MOTION_SENSOR, "off")
    await hass.async_block_till_done()
    await ctrl._activate_scene("christmas_moody", ActivationSource.USER)
    assert not ctrl.is_ambient_like
    assert ctrl.is_occupied
    assert not motion_may_light(hass, ctrl)


@pytest.mark.integration
async def test_a_persons_moody_survives_zone_off_and_turns_off_at_off(
    hass: HomeAssistant, helper_entities, network_room_config
) -> None:
    ctrl = await _setup(hass, _moody(network_room_config))
    await _moody_ambience(hass, ctrl)
    await ctrl._activate_scene("christmas_moody", ActivationSource.USER)

    hass.states.async_set(ZONE, "off")
    await hass.async_block_till_done()
    assert ctrl._state.scene_slug == "christmas_moody"

    hass.states.async_set(ZONE, "on")
    await hass.async_block_till_done()
    await ctrl.lighting_off(ActivationSource.REMOTE)
    assert ctrl._state.is_off


@pytest.mark.integration
async def test_switching_the_mode_moves_scenes_ambience_lit(
    hass: HomeAssistant, helper_entities, network_room_config
) -> None:
    ctrl = await _setup(hass, _moody(network_room_config))
    await _select(hass, "input_select.ambient_scene", "holiday")
    await _select(hass, "input_select.holiday_mode", "christmas")
    await ctrl._activate_scene("off_internal", ActivationSource.USER)
    hass.states.async_set(ZONE, "on")
    await hass.async_block_till_done()
    ctrl.ambience_enabled = True
    await ctrl.handle_ambient_enabled()
    _owned_by_ambience(ctrl, "christmas_ambient")

    await _select(hass, "input_select.ambient_scene", "moody")
    _owned_by_ambience(ctrl)
    await _select(hass, "input_select.ambient_scene", "holiday")
    _owned_by_ambience(ctrl, "christmas_ambient")

    await ctrl._activate_scene("circadian", ActivationSource.REMOTE)
    await _select(hass, "input_select.ambient_scene", "moody")
    assert ctrl._state.scene_slug == "circadian"


@pytest.mark.integration
async def test_switching_to_moody_turns_off_an_area_without_one(
    hass: HomeAssistant, helper_entities, network_room_config
) -> None:
    ctrl = await _setup(hass, network_room_config)
    await _select(hass, "input_select.holiday_mode", "christmas")
    await ctrl._activate_scene("ambient", ActivationSource.AMBIENCE)
    await _select(hass, "input_select.ambient_scene", "moody")
    assert ctrl._state.is_off


@pytest.mark.integration
async def test_leaving_moody_lights_an_area_it_left_off(
    hass: HomeAssistant, helper_entities, network_room_config
) -> None:
    ctrl = await _setup(hass, network_room_config)
    await _moody_ambience(hass, ctrl)
    assert ctrl._state.is_off

    await _select(hass, "input_select.ambient_scene", "holiday")
    _owned_by_ambience(ctrl, "christmas")
    await _select(hass, "input_select.ambient_scene", "moody")
    assert ctrl._state.is_off
    await _select(hass, "input_select.ambient_scene", "ambient")
    _owned_by_ambience(ctrl, "ambient")


@pytest.mark.integration
async def test_a_mode_change_leaves_an_off_area_dark_without_ambience(
    hass: HomeAssistant, helper_entities, network_room_config
) -> None:
    ctrl = await _setup(hass, network_room_config)
    await _moody_ambience(hass, ctrl)
    ctrl.ambience_enabled = False
    await _select(hass, "input_select.ambient_scene", "holiday")
    assert ctrl._state.is_off

    ctrl.ambience_enabled = True
    hass.states.async_set(ZONE, "off")
    await hass.async_block_till_done()
    await _select(hass, "input_select.ambient_scene", "ambient")
    assert ctrl._state.is_off


@pytest.mark.integration
async def test_a_mode_change_leaves_an_area_someone_turned_off_dark(
    hass: HomeAssistant, helper_entities, network_room_config
) -> None:
    ctrl = await _setup(hass, _moody(network_room_config))
    await _moody_ambience(hass, ctrl)
    await ctrl.lighting_off(ActivationSource.REMOTE)
    assert ctrl._state.is_off

    await _select(hass, "input_select.ambient_scene", "holiday")
    assert ctrl._state.is_off
    await _select(hass, "input_select.ambient_scene", "ambient")
    assert ctrl._state.is_off


def _block_scene(ctrl, slug: str) -> asyncio.Event:
    """Hold the light commands for *slug* until the returned event is set."""
    real_apply = ctrl._apply_scene_data
    release = asyncio.Event()

    async def slow_apply(applied, transition):
        if applied == slug:
            await release.wait()
        await real_apply(applied, transition)

    ctrl._apply_scene_data = slow_apply
    return release


@pytest.mark.integration
async def test_flipping_back_to_moody_mid_change_leaves_an_area_without_one_off(
    hass: HomeAssistant, helper_entities, network_room_config
) -> None:
    ctrl = await _setup(hass, network_room_config)
    await _moody_ambience(hass, ctrl)
    release = _block_scene(ctrl, "christmas")

    hass.states.async_set("input_select.ambient_scene", "holiday")
    await asyncio.sleep(0)
    hass.states.async_set("input_select.ambient_scene", "moody")
    await asyncio.sleep(0)
    release.set()
    await hass.async_block_till_done()
    assert ctrl._state.is_off


@pytest.mark.integration
async def test_flipping_back_to_moody_mid_change_keeps_the_moody_scene(
    hass: HomeAssistant, helper_entities, network_room_config
) -> None:
    ctrl = await _setup(hass, _moody(network_room_config))
    await _moody_ambience(hass, ctrl)
    release = _block_scene(ctrl, "christmas_ambient")

    hass.states.async_set("input_select.ambient_scene", "holiday")
    await asyncio.sleep(0)
    hass.states.async_set("input_select.ambient_scene", "moody")
    await asyncio.sleep(0)
    release.set()
    await hass.async_block_till_done()
    _owned_by_ambience(ctrl)


@pytest.mark.integration
async def test_flipping_back_mid_turn_off_lights_the_ambient_scene_again(
    hass: HomeAssistant, helper_entities, network_room_config
) -> None:
    ctrl = await _setup(hass, network_room_config)
    await _moody_ambience(hass, ctrl)
    await _select(hass, "input_select.ambient_scene", "ambient")
    _owned_by_ambience(ctrl, "ambient")

    real_off = ctrl._turn_off_all_lights
    release = asyncio.Event()

    async def slow_off(transition=None):
        await release.wait()
        await real_off(transition)

    ctrl._turn_off_all_lights = slow_off
    hass.states.async_set("input_select.ambient_scene", "moody")
    await asyncio.sleep(0)
    hass.states.async_set("input_select.ambient_scene", "ambient")
    await asyncio.sleep(0)
    release.set()
    await hass.async_block_till_done()
    _owned_by_ambience(ctrl, "ambient")


@pytest.mark.integration
async def test_a_mode_change_does_not_retry_over_a_persons_newer_scene(
    hass: HomeAssistant, helper_entities, network_room_config
) -> None:
    ctrl = await _setup(hass, _moody(network_room_config))
    await _moody_ambience(hass, ctrl)

    real_apply = ctrl._apply_scene_data
    gates = {"christmas_ambient": asyncio.Event(), "christmas": asyncio.Event()}
    applied: list[str] = []

    async def slow_apply(slug, transition):
        applied.append(slug)
        if slug in gates:
            await gates[slug].wait()
        await real_apply(slug, transition)

    ctrl._apply_scene_data = slow_apply
    hass.states.async_set("input_select.ambient_scene", "holiday")
    await asyncio.sleep(0)
    person = hass.async_create_task(ctrl._activate_scene("christmas", ActivationSource.REMOTE))
    await asyncio.sleep(0)
    gates["christmas_ambient"].set()
    await asyncio.sleep(0.01)
    gates["christmas"].set()
    await person
    await hass.async_block_till_done()
    assert applied.count("christmas_ambient") == 1
    assert ctrl._state.scene_slug == "christmas"
    assert ctrl._state.source == ActivationSource.REMOTE


@pytest.mark.integration
async def test_holiday_change_in_moody_mode_lights_moody_and_none_turns_it_off(
    hass: HomeAssistant, helper_entities, network_room_config
) -> None:
    ctrl = await _setup(hass, _moody(network_room_config))
    await _select(hass, "input_select.ambient_scene", "moody")
    await _select(hass, "input_select.holiday_mode", "christmas")
    assert ctrl._state.scene_slug == "christmas_moody"
    assert ctrl._state.source == ActivationSource.HOLIDAY
    assert ctrl.is_ambient_like

    await _select(hass, "input_select.holiday_mode", "halloween")
    assert ctrl._state.is_off


@pytest.mark.integration
async def test_ambience_moody_stays_ambient_like_across_a_restart(
    hass: HomeAssistant, helper_entities, network_room_config
) -> None:
    ctrl = await _setup(hass, _moody(network_room_config))
    await _moody_ambience(hass, ctrl)
    saved = ctrl.state_dict()
    ctrl.load_persisted_state(saved)
    ctrl.reconcile_startup_state()
    _owned_by_ambience(ctrl)


@pytest.mark.integration
async def test_switching_the_mode_moves_a_holiday_lit_moody_scene(
    hass: HomeAssistant, helper_entities, network_room_config
) -> None:
    ctrl = await _setup(hass, _moody(network_room_config))
    await _select(hass, "input_select.ambient_scene", "moody")
    await _select(hass, "input_select.holiday_mode", "christmas")
    assert ctrl._state.source == ActivationSource.HOLIDAY

    await _select(hass, "input_select.ambient_scene", "holiday")
    assert ctrl._state.scene_slug == "christmas_ambient"
    assert ctrl._state.source == ActivationSource.HOLIDAY
    await _select(hass, "input_select.ambient_scene", "moody")
    assert ctrl._state.scene_slug == "christmas_moody"


@pytest.mark.integration
async def test_holiday_change_moves_an_ambience_moody_scene(
    hass: HomeAssistant, helper_entities, network_room_config
) -> None:
    ctrl = await _setup(hass, _moody(network_room_config))
    await _moody_ambience(hass, ctrl)
    _owned_by_ambience(ctrl)

    await _select(hass, "input_select.holiday_mode", "none")
    _owned_by_ambience(ctrl, "ambient")

    await ctrl._activate_scene("christmas_moody", ActivationSource.AMBIENCE)
    await _select(hass, "input_select.holiday_mode", "halloween")
    assert ctrl._state.is_off


@pytest.mark.integration
async def test_an_unavailable_mode_moves_nothing(
    hass: HomeAssistant, helper_entities, network_room_config
) -> None:
    ctrl = await _setup(hass, _moody(network_room_config))
    await _moody_ambience(hass, ctrl)
    for state in ("unavailable", "moody", "unknown", "moody"):
        hass.states.async_set("input_select.ambient_scene", state)
        await hass.async_block_till_done()
        _owned_by_ambience(ctrl)


@pytest.mark.integration
async def test_a_mode_change_yields_to_a_newer_scene(
    hass: HomeAssistant, helper_entities, network_room_config
) -> None:
    ctrl = await _setup(hass, _moody(network_room_config))
    await _moody_ambience(hass, ctrl)
    hass.states.async_set("input_select.ambient_scene", "holiday")

    real_apply = ctrl._apply_scene_data
    release = asyncio.Event()

    async def slow_apply(slug, transition):
        if slug == "christmas_ambient":
            await release.wait()
        await real_apply(slug, transition)

    ctrl._apply_scene_data = slow_apply
    remap = hass.async_create_task(ctrl.handle_ambient_scene_changed())
    await asyncio.sleep(0)
    await ctrl._activate_scene("circadian", ActivationSource.REMOTE)
    release.set()
    await remap
    assert ctrl._state.scene_slug == "circadian"
    assert ctrl._state.source == ActivationSource.REMOTE

"""The scene machine and area model with input_select.ambient_scene set to moody.

The controller resolves moody_target: the area's <holiday>_moody scene, or
off_internal when it has none. A moody scene plays the ambient role only when
ambience or a holiday change lit it.
"""

from __future__ import annotations

import pytest

from custom_components.area_lighting import CONFIG_SCHEMA
from custom_components.area_lighting.config_schema import parse_config
from custom_components.area_lighting.const import (
    AMBIENCE_SCENES,
    HOLIDAY_MOODY_SCENES,
    holiday_moody_scene,
)
from custom_components.area_lighting.scene_machine import (
    ActionType,
    determine_off_action,
    determine_off_fade_action,
    determine_on_action,
)

SCENES = {"ambient", "christmas", "christmas_ambient", "christmas_moody", "circadian", "night"}


def _off(current, *, source="user", ambience=True, target="christmas_moody", fade=False):
    decide = determine_off_fade_action if fade else determine_off_action
    return decide(
        current_scene=current,
        source=source,
        ambient_zone_enabled=ambience,
        area_ambience_enabled=ambience,
        holiday_mode="christmas",
        ambient_scene_mode="moody",
        has_ambient_scene=True,
        holiday_ambient_slug="christmas_ambient",
        moody_target=target,
    )


def _motion(current, source, *, override=True):
    return determine_on_action(
        current_scene=current,
        scene_slugs=SCENES,
        dimmed=False,
        triggered_by_motion=True,
        motion_override_ambient=override,
        holiday_mode="christmas",
        night_mode=False,
        current_source=source,
    )


def test_constants():
    assert {"christmas_moody", "halloween_moody"} == HOLIDAY_MOODY_SCENES
    assert holiday_moody_scene("halloween") == "halloween_moody"
    assert HOLIDAY_MOODY_SCENES <= AMBIENCE_SCENES


@pytest.mark.parametrize("fade", [False, True])
@pytest.mark.parametrize("current", ["christmas", "circadian", "night"])
def test_off_from_a_lit_scene_goes_to_the_moody_scene_owned_by_ambience(current, fade):
    action = _off(current, fade=fade)
    assert action.action == ActionType.ACTIVATE_AMBIENCE_SCENE
    assert action.scene_slug == "christmas_moody"


def test_off_in_an_area_without_a_moody_scene_turns_off():
    action = _off("circadian", target="off_internal")
    assert (action.action, action.scene_slug) == (ActionType.ACTIVATE_SCENE, "off_internal")


@pytest.mark.parametrize("source", ["ambience", "holiday", "user", "remote"])
@pytest.mark.parametrize("current", ["christmas_moody", "christmas_ambient", "ambient"])
def test_off_from_an_ambient_role_scene_turns_off(current, source):
    """Whoever lit it, off does not trade one ambient scene for another."""
    action = _off(current, source=source)
    assert (action.action, action.scene_slug) == (ActionType.ACTIVATE_SCENE, "off_internal")


def test_off_without_ambience_turns_off():
    action = _off("christmas", ambience=False)
    assert action.scene_slug == "off_internal"


def test_no_moody_target_keeps_the_holiday_rules():
    action = _off("christmas", target=None)
    assert action.action == ActionType.ACTIVATE_SCENE
    assert action.scene_slug == "ambient"


@pytest.mark.parametrize("source", ["ambience", "holiday"])
def test_motion_steps_up_from_an_ambience_owned_moody_scene(source):
    assert _motion("christmas_moody", source).action == ActionType.ACTIVATE_HOLIDAY_SCENE
    assert _motion("christmas_moody", source, override=False).action == ActionType.NOOP


@pytest.mark.parametrize("source", ["user", "remote", "restored", "leader", "motion"])
def test_motion_leaves_a_persons_moody_scene_alone(source):
    assert _motion("christmas_moody", source).action == ActionType.NOOP


def test_area_model_ambient_like_and_moody_slug():
    area = parse_config(
        CONFIG_SCHEMA(
            {
                "area_lighting": {
                    "areas": [
                        {
                            "id": "kitchen",
                            "name": "Kitchen",
                            "scenes": [{"id": s, "name": s} for s in sorted(SCENES)],
                        }
                    ]
                }
            }
        )["area_lighting"]
    ).areas[0]
    assert area.holiday_moody_slug("christmas") == "christmas_moody"
    assert area.holiday_moody_slug("halloween") is None
    assert area.is_ambient_like("christmas_moody", "ambience")
    assert area.is_ambient_like("christmas_moody", "holiday")
    assert not area.is_ambient_like("christmas_moody", "user")
    assert not area.is_ambient_like("christmas_moody", "restored")
    assert area.is_ambient_like("christmas_ambient", "user")
    assert not area.is_ambient_like("christmas", "user")

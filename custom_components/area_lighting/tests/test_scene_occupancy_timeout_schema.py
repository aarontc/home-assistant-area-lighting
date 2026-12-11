"""Schema validation of a scene's `occupancy_timeout` option."""

from __future__ import annotations

import pytest
import voluptuous as vol

from custom_components.area_lighting.config_schema import AREA_SCHEMA, SCENE_SCHEMA, parse_config


def _area(**scene_options) -> dict:
    return {
        "id": "kitchen",
        "name": "Kitchen",
        "lights": [{"id": "light.kitchen_overhead"}],
        "scenes": [{"id": "moody", "name": "Moody", **scene_options}],
    }


def _scene(**scene_options):
    return parse_config({"areas": [AREA_SCHEMA(_area(**scene_options))]}).areas[0].scenes[0]


def test_occupancy_timeout_defaults_to_true():
    assert _scene().occupancy_timeout is True


@pytest.mark.parametrize("value", [False, True])
def test_occupancy_timeout_is_parsed(value):
    assert _scene(occupancy_timeout=value).occupancy_timeout is value


@pytest.mark.parametrize("value", [0, 1, 42, 0.5, "false", "off", "maybe", [False], {"off": True}])
def test_occupancy_timeout_non_boolean_is_rejected(value):
    with pytest.raises(
        vol.Invalid, match=r"area 'kitchen', scene 'moody': occupancy_timeout must be true or false"
    ):
        AREA_SCHEMA(_area(occupancy_timeout=value))


@pytest.mark.parametrize("value", [0, "false"])
def test_scene_schema_rejects_non_boolean_occupancy_timeout(value):
    with pytest.raises(
        vol.Invalid, match=r"scene 'moody': occupancy_timeout must be true or false"
    ):
        SCENE_SCHEMA({"id": "moody", "name": "Moody", "occupancy_timeout": value})

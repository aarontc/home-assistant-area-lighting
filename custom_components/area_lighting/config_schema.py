"""Voluptuous schemas for the Area Lighting integration."""

from __future__ import annotations

import math
import re
from collections.abc import Callable

import voluptuous as vol
from homeassistant.helpers import config_validation as cv
from homeassistant.util import slugify

from .const import (
    ALL_ROLES,
    CIRCADIAN_BRIGHTNESS,
    CIRCADIAN_CT,
    CIRCADIAN_RGB,
    DEFAULT_CIRCADIAN_INTERVAL_SECONDS,
    DEFAULT_CIRCADIAN_KELVIN_CROSSFADE_SECONDS,
    DEFAULT_CIRCADIAN_MAX_COLORTEMP,
    DEFAULT_CIRCADIAN_MIN_COLORTEMP,
    DEFAULT_CIRCADIAN_TRANSITION_SECONDS,
    HOLIDAY_AMBIENT_SCENES,
    HOLIDAY_SCENES,
    SCENE_CIRCADIAN,
    SCENE_DAYLIGHT,
    SCENE_EVENING,
    SCENE_LIGHT_ON_ATTRIBUTES,
    SCENE_OFF,
    holiday_ambient_scene,
)
from .models import (
    AlertPattern,
    AlertStep,
    AnimationConfig,
    AreaConfig,
    AreaLightingConfig,
    CircadianConfig,
    CircadianGroupConfig,
    CircadianKelvinRouteConfig,
    CircadianKelvinRoutesConfig,
    LightConfig,
    LinkedMotionConfig,
    LinkedMotionMapping,
    LutronRemoteConfig,
    MotionLightCondition,
    SceneConfig,
)
from .state_storage import GLOBAL_STATE_KEY


def _removed(message: str) -> Callable[[object], None]:
    """Validator for a key that no longer exists: always raises `message`."""

    def validate(_value: object) -> None:
        raise vol.Invalid(message)

    return validate


def _validate_sleep_state_present(value: dict) -> dict:
    if "sleep_entity" in value and "sleep_state" not in value:
        raise vol.Invalid("sleep_state is required when sleep_entity is set")
    return value


CIRCADIAN_GROUP_SCHEMA = vol.All(
    vol.Schema(
        {
            vol.Required("name"): cv.string,
            vol.Optional("max_brightness"): vol.All(int, vol.Range(min=1, max=100)),
            vol.Optional("min_brightness"): vol.All(int, vol.Range(min=1, max=100)),
            vol.Optional("sleep_entity"): cv.entity_id,
            vol.Optional("sleep_state"): vol.All(cv.ensure_list, [cv.string]),
            vol.Optional("sleep_brightness"): vol.All(int, vol.Range(min=1, max=100)),
            vol.Optional("sleep_colortemp"): vol.All(int, vol.Range(min=1000, max=10000)),
        }
    ),
    _validate_sleep_state_present,
)


def _validate_colortemp_order(value: dict) -> dict:
    if value["min_colortemp"] > value["max_colortemp"]:
        raise vol.Invalid("min_colortemp must not be above max_colortemp")
    return value


CIRCADIAN_SCHEMA = vol.All(
    vol.Schema(
        {
            vol.Optional("min_colortemp", default=DEFAULT_CIRCADIAN_MIN_COLORTEMP): vol.All(
                int, vol.Range(min=1000, max=10000)
            ),
            vol.Optional("max_colortemp", default=DEFAULT_CIRCADIAN_MAX_COLORTEMP): vol.All(
                int, vol.Range(min=1000, max=10000)
            ),
            vol.Optional("interval", default=DEFAULT_CIRCADIAN_INTERVAL_SECONDS): vol.All(
                int, vol.Range(min=1)
            ),
            vol.Optional("transition", default=DEFAULT_CIRCADIAN_TRANSITION_SECONDS): vol.All(
                vol.Coerce(float), vol.Range(min=0, max=6553)
            ),
        }
    ),
    _validate_colortemp_order,
)


def _validate_quoted_string(value: object) -> str:
    """Reject YAML booleans before converting values to strings."""
    if isinstance(value, bool):
        raise vol.Invalid(
            'YAML boolean values must be quoted, for example id: "off" or name: "Off"'
        )
    return cv.string(value)


LIGHT_SCHEMA = vol.Schema(
    {
        vol.Required("id"): cv.entity_id,
        vol.Optional("circadian_group"): vol.All(cv.string, vol.Length(min=1)),
        vol.Optional("circadian_switch"): _removed(
            "circadian_switch was renamed to circadian_group in 3.0.0"
        ),
        vol.Optional("circadian_type"): vol.In([CIRCADIAN_CT, CIRCADIAN_BRIGHTNESS, CIRCADIAN_RGB]),
        vol.Optional("roles", default=[]): vol.All(cv.ensure_list, [vol.In(ALL_ROLES)]),
        vol.Optional("scenes", default=[]): vol.All(cv.ensure_list, [_validate_quoted_string]),
        # Cluster members — if set, this LightConfig represents a Hue Zone
        # or similar batch target. Scene dispatch will coalesce per-light
        # commands into a single cluster command when all members share
        # the same target state.
        vol.Optional("members", default=[]): vol.All(cv.ensure_list, [cv.entity_id]),
    }
)


CIRCADIAN_SCENE_BOUND_KEYS = ("min_brightness", "max_brightness")


def _fill_circadian_state(value: dict) -> dict:
    # A stanza without a state reads as off to scene.turn_on.
    if value.get("circadian"):
        value.setdefault("state", "on")
    return value


# Per-entity target state inside a scene's `entities` block. Strict by design:
# only the attributes Area Lighting actually applies are allowed, so an
# unsupported key (e.g. `color_mode`, which is read-only on a light and was
# silently dropped, or a typo like `rgwb_color`) raises at config validation /
# startup instead of failing silently at apply time. The allowed color/brightness
# keys come from SCENE_LIGHT_ON_ATTRIBUTES so this allowlist and the apply paths
# share one source of truth.
SCENE_ENTITY_STATE_SCHEMA = vol.All(
    vol.Schema(
        {
            vol.Optional("state"): vol.In(["on", "off"]),
            **{
                vol.Optional(attr): object
                for attr in SCENE_LIGHT_ON_ATTRIBUTES
                if attr != "color_temp"
            },
            # Mireds, converted to color_temp_kelvin when the scene is applied.
            vol.Optional("color_temp"): vol.All(vol.Coerce(int), vol.Range(min=1)),
            vol.Optional("animate"): cv.boolean,
            vol.Optional("circadian"): vol.All(cv.boolean, vol.In([True])),
            # Bounds for a circadian: true light in this scene, in place of
            # its group's.
            **{
                vol.Optional(key): vol.All(int, vol.Range(min=1, max=100))
                for key in CIRCADIAN_SCENE_BOUND_KEYS
            },
        }
    ),
    _fill_circadian_state,
)

# Keys a circadian stanza cannot set: the curve decides the light's state.
_CIRCADIAN_EXCLUSIVE_KEYS = frozenset({*SCENE_LIGHT_ON_ATTRIBUTES, "animate"})


# Area and scene ids become part of entity ids (switch.<area>_night_mode,
# scene.<area>_<scene>), and Home Assistant rejects an entity id with a
# leading, trailing or doubled underscore anywhere in it.
# Home Assistant's object id pattern allows any Unicode digit (`\d`).
_ID_PATTERN = re.compile(r"[\da-z]+(?:_[\da-z]+)*")
_ID_RULE = "must be lowercase letters and digits separated by single underscores"


def _validate_scene_id(value: str) -> str:
    """Validate a scene id, which ends the scene's entity id."""
    if not _ID_PATTERN.fullmatch(value):
        raise vol.Invalid(f"scene id '{value}' {_ID_RULE}; use '{slugify(value) or 'scene'}'")
    return value


def _validate_animation_name(value: object) -> str:
    value = _validate_quoted_string(value)
    if not _ID_PATTERN.fullmatch(value):
        raise vol.Invalid(f"animation name '{value}' {_ID_RULE}")
    if value == "off":
        raise vol.Invalid("animation name 'off' is reserved for turning animations off")
    return value


def _animation_number(value: object) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise vol.Invalid("expected a number")
    if not math.isfinite(value):
        raise vol.Invalid("number must be finite")
    return float(value)


def _animation_integer(value: object) -> int:
    if type(value) is not int:
        raise vol.Invalid("expected an integer")
    return value


def _validate_palette_color(value: dict) -> dict:
    colors = {"hs_color", "rgb_color", "xy_color", "color_temp_kelvin"}.intersection(value)
    if len(colors) != 1:
        raise vol.Invalid("palette entry must set exactly one colour key")
    return value


ANIMATION_PALETTE_ENTRY_SCHEMA = vol.All(
    vol.Schema(
        {
            vol.Optional("hs_color"): vol.ExactSequence(
                [
                    vol.All(_animation_number, vol.Range(min=0, max=360)),
                    vol.All(_animation_number, vol.Range(min=0, max=100)),
                ]
            ),
            vol.Optional("rgb_color"): vol.ExactSequence(
                [
                    vol.All(_animation_integer, vol.Range(min=0, max=255)),
                    vol.All(_animation_integer, vol.Range(min=0, max=255)),
                    vol.All(_animation_integer, vol.Range(min=0, max=255)),
                ]
            ),
            vol.Optional("xy_color"): vol.ExactSequence(
                [
                    vol.All(_animation_number, vol.Range(min=0, max=1)),
                    vol.All(_animation_number, vol.Range(min=0, max=1)),
                ]
            ),
            vol.Optional("color_temp_kelvin"): vol.All(_animation_integer, vol.Range(min=1)),
            vol.Optional("brightness"): vol.All(_animation_integer, vol.Range(min=1, max=255)),
            vol.Optional("weight", default=1): vol.All(_animation_integer, vol.Range(min=1)),
        }
    ),
    _validate_palette_color,
)


def _validate_animation_timing(value: dict) -> dict:
    value.setdefault("transition", value["period"])
    if value["transition"] > value["period"]:
        raise vol.Invalid("transition must not exceed period", path=["transition"])
    return value


ANIMATION_SCHEMA = vol.All(
    vol.Schema(
        {
            vol.Required("period"): vol.All(_animation_number, vol.Range(min=1)),
            vol.Optional("transition"): vol.All(_animation_number, vol.Range(min=0)),
            vol.Required("palette"): vol.All(
                list, vol.Length(min=1), [ANIMATION_PALETTE_ENTRY_SCHEMA]
            ),
        }
    ),
    _validate_animation_timing,
)
ANIMATIONS_SCHEMA = vol.Schema({_validate_animation_name: ANIMATION_SCHEMA})


def _validate_circadian_stanza(target: dict, context: str) -> None:
    try:
        circadian = cv.boolean(target["circadian"])
    except vol.Invalid as err:
        raise vol.Invalid(f"{context}: circadian: {err}") from err
    if not circadian:
        raise vol.Invalid(f"{context}: circadian: false is the default; delete the key")
    if target.get("state") == "off":
        raise vol.Invalid(f"{context}: circadian: true cannot be combined with state: off")
    companions = sorted(_CIRCADIAN_EXCLUSIVE_KEYS.intersection(target))
    if companions:
        raise vol.Invalid(
            f"{context}: circadian: true cannot be combined with {', '.join(companions)}"
        )


def _validate_scene_options(value: dict, area_id: str | None = None) -> dict:
    if not isinstance(value, dict):
        return value
    context = f"scene '{value.get('id', '?')}'"
    if area_id is not None:
        context = f"area '{area_id}', {context}"
    animations = value.get("animations", [])
    if "animations" in value:
        if not isinstance(animations, list):
            raise vol.Invalid(f"{context}: animations must be a list")
        for name in animations:
            try:
                _validate_animation_name(name)
            except vol.Invalid as err:
                raise vol.Invalid(f"{context}: animations: {err}") from err
        if len(set(animations)) != len(animations):
            raise vol.Invalid(f"{context}: animations must not repeat a name")
        if not isinstance(value.get("entities"), dict):
            raise vol.Invalid(f"{context}: animations requires an entities map")
    if "occupancy_timeout" in value and not isinstance(value["occupancy_timeout"], bool):
        raise vol.Invalid(f"{context}: occupancy_timeout must be true or false")
    entities = value.get("entities", {})
    if not isinstance(entities, dict):
        return value
    for entity_id, target in entities.items():
        if not isinstance(target, dict):
            continue
        if "circadian" in target:
            _validate_circadian_stanza(target, f"{context}: entity '{entity_id}'")
        else:
            bounds = [key for key in CIRCADIAN_SCENE_BOUND_KEYS if key in target]
            if bounds:
                raise vol.Invalid(
                    f"{context}: entity '{entity_id}': {', '.join(bounds)} requires circadian: true"
                )
        if "animate" not in target:
            continue
        if not animations:
            raise vol.Invalid(f"{context}: entity '{entity_id}': animate requires animations")
        try:
            cv.boolean(target["animate"])
        except vol.Invalid as err:
            raise vol.Invalid(f"{context}: entity '{entity_id}': animate: {err}") from err
    return value


SCENE_SCHEMA = vol.All(
    _validate_scene_options,
    vol.Schema(
        {
            vol.Required("id"): vol.All(_validate_quoted_string, _validate_scene_id),
            vol.Required("name"): _validate_quoted_string,
            vol.Optional("group_exclude", default=[]): vol.All(cv.ensure_list, [cv.entity_id]),
            vol.Optional("cycle"): vol.All(cv.ensure_list, [_validate_quoted_string]),
            # Per-light state data for the scene, keyed by entity_id.
            vol.Optional("entities"): {cv.entity_id: SCENE_ENTITY_STATE_SCHEMA},
            vol.Optional("icon"): cv.icon,
            vol.Optional("animations"): [_validate_animation_name],
            vol.Optional("occupancy_timeout"): bool,
        }
    ),
)

CIRCADIAN_KELVIN_ROUTE_SCHEMA = vol.Schema(
    {
        vol.Optional("kelvin_range"): vol.All(
            vol.ExactSequence(
                [
                    vol.All(int, vol.Range(min=1000, max=10000)),
                    vol.All(int, vol.Range(min=1000, max=10000)),
                ]
            ),
        ),
        vol.Required("lights"): vol.All(cv.ensure_list, vol.Length(min=1), [cv.entity_id]),
    }
)

CIRCADIAN_KELVIN_ROUTES_SCHEMA = vol.Schema(
    {
        vol.Optional("source"): _removed(
            "circadian_kelvin_routes.source was removed in 3.0.0: routes follow the "
            "integration's own circadian color temperature; delete the key"
        ),
        vol.Optional("crossfade_seconds"): vol.All(vol.Coerce(float), vol.Range(min=0)),
        vol.Required("routes"): vol.All(
            cv.ensure_list,
            vol.Length(min=2),
            [CIRCADIAN_KELVIN_ROUTE_SCHEMA],
        ),
    }
)


def _validate_motion_light_condition(value: dict) -> dict:
    """Enforce mutual-exclusion rules not expressible via the base schema."""
    has_single = "entity_id" in value
    has_multi = "entity_ids" in value
    if has_single and has_multi:
        raise vol.Invalid(
            "motion_light_condition: specify either 'entity_id' or 'entity_ids', not both"
        )
    if not has_single and not has_multi:
        raise vol.Invalid("motion_light_condition: one of 'entity_id' or 'entity_ids' is required")
    if has_multi and "aggregate" not in value:
        raise vol.Invalid(
            "motion_light_condition: 'aggregate' is required when 'entity_ids' is set"
        )
    if has_multi and "state" in value:
        raise vol.Invalid(
            "motion_light_condition: 'state' is not supported with 'entity_ids' "
            "(string-state matching does not aggregate)"
        )
    return value


MOTION_LIGHT_CONDITION_SCHEMA = vol.All(
    vol.Schema(
        {
            vol.Optional("entity_id"): cv.entity_id,
            vol.Optional("entity_ids"): vol.All(
                cv.ensure_list,
                vol.Length(min=1),
                [cv.entity_id],
            ),
            vol.Optional("aggregate"): vol.In(["average", "min", "max"]),
            vol.Optional("state"): cv.string,
            vol.Optional("attribute"): cv.string,
            vol.Optional("above"): vol.Coerce(float),
            vol.Optional("below"): vol.Coerce(float),
        }
    ),
    _validate_motion_light_condition,
)


# Scenes the on button already places itself, plus off.
_ON_SEQUENCE_RESERVED = frozenset(
    {SCENE_OFF, SCENE_CIRCADIAN, SCENE_DAYLIGHT, SCENE_EVENING, *HOLIDAY_SCENES}
)


def _validate_button_keys(value: object) -> object:
    """Reject an unquoted ``on`` key, which YAML reads as a boolean."""
    if isinstance(value, dict) and any(isinstance(k, bool) for k in value):
        raise vol.Invalid('YAML reads on: as a boolean; quote the key, for example "on": [study]')
    return value


LUTRON_BUTTON_OVERRIDES_SCHEMA = vol.Schema(
    {
        vol.Optional("favorite"): vol.Any(
            _validate_quoted_string, vol.All(cv.ensure_list, [_validate_quoted_string])
        ),
        vol.Optional("on"): vol.All(cv.ensure_list, [_validate_quoted_string], vol.Length(min=1)),
    }
)

LUTRON_REMOTE_SCHEMA = vol.Schema(
    {
        vol.Required("id"): cv.string,
        vol.Required("name"): cv.string,
        vol.Optional("additional_actions", default={}): dict,
        vol.Optional("buttons", default={}): vol.All(
            _validate_button_keys, LUTRON_BUTTON_OVERRIDES_SCHEMA
        ),
    }
)

TIMER_DURATION_SCHEMA = vol.Schema(
    {
        vol.Optional("off"): cv.string,
        vol.Optional("night_off"): cv.string,
    }
)

LINKED_MOTION_MAPPING_SCHEMA = vol.Schema(
    {
        vol.Required("local_scene"): _validate_quoted_string,
        vol.Optional("remote_scene"): vol.Any(None, _validate_quoted_string),
    }
)

LINKED_MOTION_ENTRY_SCHEMA = vol.Schema(
    {
        vol.Required("remote_area"): cv.string,
        vol.Required("default"): LINKED_MOTION_MAPPING_SCHEMA,
        vol.Optional("when_remote_scene", default={}): {
            _validate_quoted_string: LINKED_MOTION_MAPPING_SCHEMA
        },
    }
)

ALERT_STEP_SCHEMA = vol.Schema(
    {
        vol.Required("target"): vol.In(["all", "color", "white"]),
        vol.Required("state"): vol.In(["on", "off"]),
        vol.Optional("delay", default=0.0): vol.All(vol.Coerce(float), vol.Range(min=0)),
        vol.Optional("brightness"): vol.All(int, vol.Range(min=0, max=255)),
        vol.Optional("rgb_color"): vol.All(
            vol.ExactSequence([int, int, int]),
        ),
        vol.Optional("color_temp_kelvin"): vol.All(int, vol.Range(min=1000, max=10000)),
        vol.Optional("hs_color"): vol.All(
            vol.ExactSequence([vol.Coerce(float), vol.Coerce(float)]),
        ),
        vol.Optional("xy_color"): vol.All(
            vol.ExactSequence([vol.Coerce(float), vol.Coerce(float)]),
        ),
        vol.Optional("transition"): vol.All(vol.Coerce(float), vol.Range(min=0)),
    }
)

ALERT_PATTERN_SCHEMA = vol.Schema(
    {
        vol.Required("steps"): vol.All(cv.ensure_list, vol.Length(min=1), [ALERT_STEP_SCHEMA]),
        vol.Optional("delay", default=0.0): vol.All(vol.Coerce(float), vol.Range(min=0)),
        vol.Optional("repeat", default=1): vol.All(int, vol.Range(min=1)),
        vol.Optional("start_inverted", default=False): cv.boolean,
        vol.Optional("restore", default=True): cv.boolean,
    }
)


RESERVED_AREA_IDS = {
    "global": "per-area switch unique ids collide with global master switch unique ids",
    "area_lighting": "per-area switch entity ids collide with global master switch entity ids",
    "all": "area_lighting.alert treats area_id 'all' as every area",
}


def _validate_area_id(value: str) -> str:
    """Validate an area id's syntax and reject reserved ids.

    Persisted state keys share a flat namespace with area ids; keys
    beginning with a double underscore (such as GLOBAL_STATE_KEY,
    "__global__") are reserved for internal storage, so an area id
    there would cross-write area and internal state. The ids in
    RESERVED_AREA_IDS would collide with the global master switches or the
    alert service's broadcast target.
    """
    if value.startswith("__"):
        raise vol.Invalid(
            f"area id '{value}' is reserved: ids beginning with '__' collide "
            f"with internal storage keys such as '{GLOBAL_STATE_KEY}'"
        )
    if value in RESERVED_AREA_IDS:
        raise vol.Invalid(
            f"area id '{value}' is reserved: {RESERVED_AREA_IDS[value]}; use '{value}_area'"
        )
    if not _ID_PATTERN.fullmatch(value):
        suggestion = slugify(value) or "room"
        if suggestion in RESERVED_AREA_IDS:
            suggestion += "_area"
        raise vol.Invalid(f"area id '{value}' {_ID_RULE}; use '{suggestion}'")
    return value


def _validate_area_scene_options(value: dict) -> dict:
    if isinstance(value, dict) and isinstance(value.get("scenes", []), list):
        for scene in value.get("scenes", []):
            _validate_scene_options(scene, value.get("id", "?"))
    return value


def _validate_holiday_ambient_scenes(value: dict) -> dict:
    """Require each <holiday>_ambient scene's holiday scene in the same area.

    Without it the area would read the holiday as none and never light either.
    """
    slugs = {scene["id"] for scene in value["scenes"]}
    for holiday in sorted(HOLIDAY_SCENES):
        ambient = holiday_ambient_scene(holiday)
        if ambient in slugs and holiday not in slugs:
            raise vol.Invalid(
                f"area '{value['id']}': scene '{ambient}' requires a '{holiday}' scene "
                f"in the same area"
            )
    return value


AREA_SCHEMA = vol.All(
    _validate_area_scene_options,
    vol.Schema(
        {
            vol.Required("id"): vol.All(_validate_quoted_string, _validate_area_id),
            vol.Required("name"): cv.string,
            vol.Optional("enabled", default=True): cv.boolean,
            vol.Optional("event_handlers", default=True): cv.boolean,
            vol.Optional("icon"): cv.string,
            vol.Optional("special"): cv.string,
            vol.Optional("ambient_lighting_zone"): cv.string,
            # D3: per-area brightness step override (integer percentage)
            vol.Optional("brightness_step_pct"): vol.All(int, vol.Range(min=1, max=100)),
            # D6: per-area night-mode fade duration override
            vol.Optional("night_fadeout_seconds"): vol.All(vol.Coerce(float), vol.Range(min=0)),
            vol.Optional("leader_area_id"): cv.string,
            vol.Optional("follow_leader_deactivation", default=False): cv.boolean,
            vol.Optional("circadian_groups", default=[]): vol.All(
                cv.ensure_list, [CIRCADIAN_GROUP_SCHEMA]
            ),
            vol.Optional("circadian_switches"): _removed(
                "circadian_switches was renamed to circadian_groups in 3.0.0"
            ),
            vol.Optional("lights", default=[]): vol.All(cv.ensure_list, [LIGHT_SCHEMA]),
            vol.Optional("light_clusters", default=[]): vol.All(cv.ensure_list, [LIGHT_SCHEMA]),
            vol.Optional("scenes", default=[]): vol.All(cv.ensure_list, [SCENE_SCHEMA]),
            vol.Optional("lutron_remotes", default=[]): vol.All(
                cv.ensure_list, [LUTRON_REMOTE_SCHEMA]
            ),
            vol.Optional("motion_light_motion_sensor_ids"): vol.All(cv.ensure_list, [cv.entity_id]),
            vol.Optional("motion_light_conditions", default=[]): vol.All(
                cv.ensure_list, [MOTION_LIGHT_CONDITION_SCHEMA]
            ),
            vol.Optional("motion_light_timer_durations", default={}): TIMER_DURATION_SCHEMA,
            vol.Optional("occupancy_light_sensor_ids"): vol.All(cv.ensure_list, [cv.entity_id]),
            vol.Optional("occupancy_light_timer_durations", default={}): TIMER_DURATION_SCHEMA,
            vol.Optional("light_sync_entity_ids", default=[]): vol.All(
                cv.ensure_list, [cv.entity_id]
            ),
            vol.Optional("linked_motion", default=[]): vol.All(
                cv.ensure_list, [LINKED_MOTION_ENTRY_SCHEMA]
            ),
            vol.Optional("circadian_kelvin_routes"): CIRCADIAN_KELVIN_ROUTES_SCHEMA,
            # Dashboard fields (ignored by component, kept for config compatibility)
            vol.Optional("overview"): dict,
        }
    ),
    _validate_holiday_ambient_scenes,
)


def parse_config(raw: dict) -> AreaLightingConfig:
    """Parse validated config dict into typed dataclass models."""
    areas = []
    for area_raw in raw.get("areas", []):
        area_id = area_raw["id"]
        area_name = area_raw["name"]

        circadian_groups = [CircadianGroupConfig(**g) for g in area_raw.get("circadian_groups", [])]

        lights = [
            LightConfig(
                id=light_raw["id"],
                circadian_group=light_raw.get("circadian_group"),
                circadian_type=light_raw.get("circadian_type"),
                roles=light_raw.get("roles", []),
                scenes=light_raw.get("scenes", []),
                members=light_raw.get("members", []),
            )
            for light_raw in area_raw.get("lights", [])
        ]

        light_clusters = [
            LightConfig(
                id=light_raw["id"],
                circadian_group=light_raw.get("circadian_group"),
                circadian_type=light_raw.get("circadian_type"),
                roles=light_raw.get("roles", []),
                scenes=light_raw.get("scenes", []),
                members=light_raw.get("members", []),
            )
            for light_raw in area_raw.get("light_clusters", [])
        ]

        scenes = [
            SceneConfig(
                slug=s["id"],
                name=s["name"],
                area_id=area_id,
                group_exclude=s.get("group_exclude", []),
                cycle=s.get("cycle"),
                entities=s.get("entities"),
                icon=s.get("icon"),
                animations=s.get("animations", []),
                occupancy_timeout=s.get("occupancy_timeout", True),
            )
            for s in area_raw.get("scenes", [])
        ]

        motion_conditions = [
            MotionLightCondition(
                entity_id=c.get("entity_id"),
                entity_ids=c.get("entity_ids"),
                aggregate=c.get("aggregate"),
                state=c.get("state"),
                attribute=c.get("attribute"),
                above=c.get("above"),
                below=c.get("below"),
            )
            for c in area_raw.get("motion_light_conditions", [])
        ]

        scene_slugs = {s["id"] for s in area_raw.get("scenes", [])}

        remotes = []
        for r in area_raw.get("lutron_remotes", []):
            buttons = r.get("buttons", {})
            favorite_raw = buttons.get("favorite")
            favorite_cycle: list[str] = []
            if favorite_raw is not None:
                targets = [favorite_raw] if isinstance(favorite_raw, str) else list(favorite_raw)
                self_area_prefix = f"scene.{area_id}_"
                for slug in targets:
                    if slug.startswith("scene."):
                        if len(targets) > 1:
                            raise vol.Invalid(
                                f"remote '{r['name']}' in area '{area_id}': "
                                f"scene entity IDs cannot appear in a favorite cycle list"
                            )
                        # If the entity_id targets this same area, validate
                        # the suffix against the area's defined scenes.
                        # Otherwise scene.turn_on silently no-ops at runtime
                        # when the entity is missing.
                        if slug.startswith(self_area_prefix):
                            suffix = slug[len(self_area_prefix) :]
                            if suffix not in scene_slugs:
                                raise vol.Invalid(
                                    f"remote '{r['name']}' in area '{area_id}': "
                                    f"buttons.favorite references '{slug}' but scene "
                                    f"'{suffix}' is not defined on this area"
                                )
                    elif slug not in scene_slugs:
                        raise vol.Invalid(
                            f"remote '{r['name']}' in area '{area_id}': "
                            f"buttons.favorite references scene slug '{slug}' "
                            f"which is not defined on this area"
                        )
                favorite_cycle = targets

            on_raw = buttons.get("on", [])
            on_sequence: list[str] = [on_raw] if isinstance(on_raw, str) else list(on_raw)
            for slug in on_sequence:
                if slug in HOLIDAY_AMBIENT_SCENES:
                    raise vol.Invalid(
                        f"remote '{r['name']}' in area '{area_id}': "
                        f"buttons.on cannot list '{slug}'; the on button "
                        f"never places a holiday's ambient scene"
                    )
                if slug in _ON_SEQUENCE_RESERVED:
                    raise vol.Invalid(
                        f"remote '{r['name']}' in area '{area_id}': "
                        f"buttons.on cannot list '{slug}'; the on button "
                        f"already places holiday, circadian, daylight and "
                        f"evening scenes"
                    )
                if slug not in scene_slugs:
                    raise vol.Invalid(
                        f"remote '{r['name']}' in area '{area_id}': "
                        f"buttons.on references scene slug '{slug}' "
                        f"which is not defined on this area"
                    )
            if len(set(on_sequence)) != len(on_sequence):
                raise vol.Invalid(
                    f"remote '{r['name']}' in area '{area_id}': "
                    f"buttons.on lists a scene more than once"
                )

            remotes.append(
                LutronRemoteConfig(
                    id=r["id"],
                    name=r["name"],
                    additional_actions=r.get("additional_actions", {}),
                    buttons=buttons,
                    favorite_cycle=favorite_cycle,
                    on_sequence=on_sequence,
                )
            )

        linked_motion = []
        for lm_raw in area_raw.get("linked_motion", []):
            default_raw = lm_raw["default"]
            default = LinkedMotionMapping(
                local_scene=default_raw["local_scene"],
                remote_scene=default_raw.get("remote_scene"),
            )
            when_map = {}
            for scene_key, mapping_raw in lm_raw.get("when_remote_scene", {}).items():
                when_map[scene_key] = LinkedMotionMapping(
                    local_scene=mapping_raw["local_scene"],
                    remote_scene=mapping_raw.get("remote_scene"),
                )
            linked_motion.append(
                LinkedMotionConfig(
                    remote_area=lm_raw["remote_area"],
                    default=default,
                    when_remote_scene=when_map,
                )
            )

        ckr_raw = area_raw.get("circadian_kelvin_routes")
        if ckr_raw is None:
            circadian_kelvin_routes = None
        else:
            parsed_routes = [
                CircadianKelvinRouteConfig(
                    lights=list(r["lights"]),
                    kelvin_range=(tuple(r["kelvin_range"]) if "kelvin_range" in r else None),
                )
                for r in ckr_raw["routes"]
            ]
            circadian_kelvin_routes = CircadianKelvinRoutesConfig(
                routes=parsed_routes,
                crossfade_seconds=ckr_raw.get(
                    "crossfade_seconds",
                    DEFAULT_CIRCADIAN_KELVIN_CROSSFADE_SECONDS,
                ),
            )

        areas.append(
            AreaConfig(
                id=area_id,
                name=area_name,
                enabled=area_raw.get("enabled", True),
                event_handlers=area_raw.get("event_handlers", True),
                icon=area_raw.get("icon"),
                special=area_raw.get("special"),
                ambient_lighting_zone=area_raw.get("ambient_lighting_zone"),
                brightness_step_pct=area_raw.get("brightness_step_pct"),
                night_fadeout_seconds=area_raw.get("night_fadeout_seconds"),
                circadian_groups=circadian_groups,
                lights=lights,
                light_clusters=light_clusters,
                scenes=scenes,
                lutron_remotes=remotes,
                motion_light_motion_sensor_ids=area_raw.get("motion_light_motion_sensor_ids"),
                motion_light_conditions=motion_conditions,
                motion_light_timer_durations=area_raw.get("motion_light_timer_durations", {}),
                occupancy_light_sensor_ids=area_raw.get("occupancy_light_sensor_ids"),
                occupancy_light_timer_durations=area_raw.get("occupancy_light_timer_durations", {}),
                light_sync_entity_ids=area_raw.get("light_sync_entity_ids", []),
                linked_motion=linked_motion,
                leader_area_id=area_raw.get("leader_area_id"),
                follow_leader_deactivation=area_raw.get("follow_leader_deactivation", False),
                circadian_kelvin_routes=circadian_kelvin_routes,
            )
        )

    alert_patterns: dict[str, AlertPattern] = {}
    for name, pat_raw in raw.get("alert_patterns", {}).items():
        steps = [
            AlertStep(
                target=s["target"],
                state=s["state"],
                delay=s.get("delay", 0.0),
                brightness=s.get("brightness"),
                rgb_color=tuple(s["rgb_color"]) if "rgb_color" in s else None,
                color_temp_kelvin=s.get("color_temp_kelvin"),
                hs_color=tuple(s["hs_color"]) if "hs_color" in s else None,
                xy_color=tuple(s["xy_color"]) if "xy_color" in s else None,
                transition=s.get("transition"),
            )
            for s in pat_raw["steps"]
        ]
        alert_patterns[name] = AlertPattern(
            steps=steps,
            delay=pat_raw.get("delay", 0.0),
            repeat=pat_raw.get("repeat", 1),
            start_inverted=pat_raw.get("start_inverted", False),
            restore=pat_raw.get("restore", True),
        )

    return AreaLightingConfig(
        areas=areas,
        alert_patterns=alert_patterns,
        scene_self_heal=raw.get("scene_self_heal", True),
        circadian=CircadianConfig(**raw.get("circadian", {})),
        animations={
            name: AnimationConfig(
                period=animation["period"],
                transition=animation.get("transition", animation["period"]),
                palette=animation["palette"],
            )
            for name, animation in raw.get("animations", {}).items()
        },
    )


def validate_scene_animations(config: AreaLightingConfig) -> None:
    """Require each scene's animations to name a configured animation."""
    for area in config.areas:
        for scene in area.scenes:
            context = f"area '{area.id}', scene '{scene.slug}'"
            if scene.animations and scene.entities is None:
                raise vol.Invalid(f"{context}: animations requires an entities map")
            if len(set(scene.animations)) != len(scene.animations):
                raise vol.Invalid(f"{context}: animations must not repeat a name")
            for name in scene.animations:
                if name not in config.animations:
                    raise vol.Invalid(
                        f"{context}: animations references unknown animation '{name}'"
                    )
            for entity_id, target in (scene.entities or {}).items():
                if "animate" in target and not scene.animations:
                    raise vol.Invalid(
                        f"{context}: entity '{entity_id}': animate requires animations"
                    )


def validate_leader_follower_graph(config: AreaLightingConfig) -> None:
    """Enforce leader/follower graph invariants.

    Raises vol.Invalid with a precise message when:
    - any leader_area_id equals the area's own id
    - any leader_area_id points to an area not defined in this config
    - any follower's leader is itself a follower (no chaining)
    """
    by_id = {a.id: a for a in config.areas}

    for area in config.areas:
        if area.leader_area_id is None:
            continue
        if area.leader_area_id == area.id:
            raise vol.Invalid(f"area '{area.id}' cannot be its own leader")
        leader = by_id.get(area.leader_area_id)
        if leader is None:
            raise vol.Invalid(
                f"area '{area.id}' references nonexistent area "
                f"'{area.leader_area_id}' as its leader"
            )
        if leader.leader_area_id is not None:
            raise vol.Invalid(
                f"area '{area.id}' follows '{leader.id}', but '{leader.id}' "
                f"already follows '{leader.leader_area_id}' — leader/follower "
                f"relationships cannot be chained"
            )


def validate_circadian_kelvin_routes(config: AreaLightingConfig) -> None:
    """Enforce semantic rules on circadian_kelvin_routes.

    For each area that declares `circadian_kelvin_routes`:
      - exactly one route must omit `kelvin_range` (the fallback)
      - banded ranges must satisfy lo <= hi
      - no two banded ranges may overlap (touching endpoints overlap)
      - every entity id in `routes[].lights` must appear in the area's
        `lights` or `light_clusters`
      - no entity id may appear in more than one route
    """
    for area in config.areas:
        ckr = area.circadian_kelvin_routes
        if ckr is None:
            continue

        fallbacks = [r for r in ckr.routes if r.is_fallback]
        if len(fallbacks) != 1:
            raise vol.Invalid(
                f"area '{area.id}': circadian_kelvin_routes must have "
                f"exactly one fallback route (got {len(fallbacks)})"
            )

        banded = [r for r in ckr.routes if not r.is_fallback]
        for r in banded:
            lo, hi = r.kelvin_range  # type: ignore[misc]
            if lo > hi:
                raise vol.Invalid(
                    f"area '{area.id}': circadian_kelvin_routes: "
                    f"kelvin_range lo ({lo}) must be <= hi ({hi})"
                )
        for i, a in enumerate(banded):
            for b in banded[i + 1 :]:
                a_lo, a_hi = a.kelvin_range  # type: ignore[misc]
                b_lo, b_hi = b.kelvin_range  # type: ignore[misc]
                if a_lo <= b_hi and b_lo <= a_hi:
                    raise vol.Invalid(
                        f"area '{area.id}': circadian_kelvin_routes: "
                        f"ranges [{a_lo}, {a_hi}] and [{b_lo}, {b_hi}] overlap"
                    )

        declared = {light.id for light in area.all_lights}
        seen: set[str] = set()
        for r in ckr.routes:
            for entity_id in r.lights:
                if entity_id not in declared:
                    raise vol.Invalid(
                        f"area '{area.id}': circadian_kelvin_routes: "
                        f"light '{entity_id}' is not declared in area's "
                        f"lights or light_clusters"
                    )
                if entity_id in seen:
                    raise vol.Invalid(
                        f"area '{area.id}': circadian_kelvin_routes: "
                        f"light '{entity_id}' appears in more than one route"
                    )
                seen.add(entity_id)


def validate_circadian_groups(config: AreaLightingConfig) -> None:
    """Enforce semantic rules on circadian groups.

    For each area:
      - group names are unique
      - a group's min_brightness is not above its max_brightness
      - every light's circadian_group names a group declared in the area
      - circadian_group and circadian_type are set together
    """
    for area in config.areas:
        names: set[str] = set()
        for group in area.circadian_groups:
            if group.name in names:
                raise vol.Invalid(
                    f"area '{area.id}': circadian group '{group.name}' is declared more than once"
                )
            names.add(group.name)
            if group.min_brightness > group.max_brightness:
                raise vol.Invalid(
                    f"area '{area.id}': circadian group '{group.name}': min_brightness "
                    f"({group.min_brightness}) must not be above max_brightness "
                    f"({group.max_brightness})"
                )
        for light in area.all_lights:
            if light.circadian_group and not light.circadian_type:
                raise vol.Invalid(
                    f"area '{area.id}': light '{light.id}': "
                    f"circadian_group is set without circadian_type"
                )
            if light.circadian_type and not light.circadian_group:
                raise vol.Invalid(
                    f"area '{area.id}': light '{light.id}': "
                    f"circadian_type is set without circadian_group"
                )
            if light.circadian_group and light.circadian_group not in names:
                raise vol.Invalid(
                    f"area '{area.id}': light '{light.id}': circadian_group "
                    f"'{light.circadian_group}' is not declared in the area's circadian_groups"
                )


def validate_scene_circadian_lights(config: AreaLightingConfig) -> None:
    """Require each circadian stanza to name a light the circadian scene drives.

    Run after validate_circadian_groups, which checks the light's group and type.
    """
    for area in config.areas:
        lights = {light.id: light for light in area.lights}
        clusters = {light.id: light.members for light in area.light_clusters}
        routed = {
            member
            for route in (
                area.circadian_kelvin_routes.routes if area.circadian_kelvin_routes else []
            )
            for entity_id in route.lights
            for member in (entity_id, *clusters.get(entity_id, ()))
        }
        for scene in area.scenes:
            for entity_id, target in (scene.entities or {}).items():
                if not target.get("circadian"):
                    continue
                context = f"area '{area.id}', scene '{scene.slug}': entity '{entity_id}'"
                if entity_id in clusters:
                    raise vol.Invalid(
                        f"{context}: circadian: true cannot name a light in light_clusters"
                    )
                light = lights.get(entity_id)
                if light is None:
                    raise vol.Invalid(
                        f"{context}: circadian: true names a light not declared in the area"
                    )
                if not light.circadian_group:
                    raise vol.Invalid(
                        f"{context}: circadian: true needs the light's circadian_group "
                        f"and circadian_type"
                    )
                for cluster_id, members in clusters.items():
                    if entity_id in members and cluster_id in (scene.entities or {}):
                        raise vol.Invalid(
                            f"{context}: circadian: true conflicts with the stanza for "
                            f"its cluster '{cluster_id}' in the same scene"
                        )
                if entity_id in routed:
                    raise vol.Invalid(
                        f"{context}: circadian: true cannot name a light in circadian_kelvin_routes"
                    )
                group = area.circadian_group_for_light(light)
                if group is None:
                    # validate_circadian_groups reports an undeclared group.
                    continue
                min_brightness = target.get("min_brightness", group.min_brightness)
                max_brightness = target.get("max_brightness", group.max_brightness)
                if min_brightness > max_brightness:
                    raise vol.Invalid(
                        f"{context}: min_brightness ({min_brightness}) must not be above "
                        f"max_brightness ({max_brightness})"
                    )

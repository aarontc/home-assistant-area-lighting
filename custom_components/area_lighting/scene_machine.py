"""Pure-function scene cycling logic for Area Lighting.

All functions in this module are free of Home Assistant dependencies,
making them trivially unit-testable.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum, auto

from .const import (
    AMBIENCE_SCENES,
    HOLIDAY_AMBIENT_SCENES,
    HOLIDAY_MOODY_SCENES,
    HOLIDAY_SCENES,
    MOODY_AMBIENT_SOURCES,
    holiday_ambient_scene,
)


class ActionType(Enum):
    """What the controller should do after the scene machine decides."""

    ACTIVATE_SCENE = auto()
    ACTIVATE_HOLIDAY_SCENE = auto()
    ACTIVATE_HOLIDAY_AMBIENT_SCENE = auto()
    # A named scene ambience owns, such as christmas_moody.
    ACTIVATE_AMBIENCE_SCENE = auto()
    SET_SUN_POSITION = auto()
    SET_SUN_POSITION_INVERTED = auto()
    NOOP = auto()


# Actions whose scene ambience owns, whatever triggered the off.
AMBIENCE_ACTIONS = frozenset(
    {ActionType.ACTIVATE_HOLIDAY_AMBIENT_SCENE, ActionType.ACTIVATE_AMBIENCE_SCENE}
)


@dataclass
class SceneAction:
    """Result from the scene machine telling the controller what to do."""

    action: ActionType
    scene_slug: str | None = None

    @classmethod
    def noop(cls) -> SceneAction:
        return cls(action=ActionType.NOOP)

    @classmethod
    def activate(cls, scene_slug: str) -> SceneAction:
        return cls(action=ActionType.ACTIVATE_SCENE, scene_slug=scene_slug)

    @classmethod
    def activate_holiday(cls) -> SceneAction:
        return cls(action=ActionType.ACTIVATE_HOLIDAY_SCENE)

    @classmethod
    def activate_holiday_ambient(cls) -> SceneAction:
        return cls(action=ActionType.ACTIVATE_HOLIDAY_AMBIENT_SCENE)

    @classmethod
    def activate_ambience(cls, scene_slug: str) -> SceneAction:
        return cls(action=ActionType.ACTIVATE_AMBIENCE_SCENE, scene_slug=scene_slug)

    @classmethod
    def sun_position(cls) -> SceneAction:
        return cls(action=ActionType.SET_SUN_POSITION)

    @classmethod
    def sun_position_inverted(cls) -> SceneAction:
        return cls(action=ActionType.SET_SUN_POSITION_INVERTED)


def _non_holiday_default(
    scene_slugs: set[str],
    night_mode: bool,
) -> SceneAction:
    """Determine the default scene when no holiday is active.

    Checks night mode first, then falls back to circadian > sun position > first generic scene.
    """
    if night_mode and "night" in scene_slugs:
        return SceneAction.activate("night")
    return _non_night_default(scene_slugs)


def _non_night_default(scene_slugs: set[str]) -> SceneAction:
    """Default scene ignoring night mode: circadian > sun position > first generic."""
    if "circadian" in scene_slugs:
        return SceneAction.activate("circadian")
    if "daylight" in scene_slugs and "evening" in scene_slugs:
        return SceneAction.sun_position()
    # Fall back to first generic scene (not off, ambient or a holiday)
    generic = sorted(scene_slugs - {"off", "off_internal"} - AMBIENCE_SCENES)
    if generic:
        return SceneAction.activate(generic[0])
    return SceneAction.noop()


def _default_sequence(
    scene_slugs: set[str],
    holiday_mode: str,
    night_mode: bool,
) -> SceneAction:
    """The full default: holiday > night > non-night default."""
    has_holiday = bool(HOLIDAY_SCENES & scene_slugs)
    if has_holiday and holiday_mode != "none" and holiday_mode in scene_slugs:
        return SceneAction.activate_holiday()
    return _non_holiday_default(scene_slugs, night_mode)


def determine_on_action(
    current_scene: str,
    scene_slugs: set[str],
    dimmed: bool,
    triggered_by_motion: bool,
    motion_override_ambient: bool,
    holiday_mode: str,
    night_mode: bool,
    current_source: str = "user",
) -> SceneAction:
    """Determine what scene to activate when 'on' is pressed/triggered.

    Args:
        current_scene: The area's current scene slug (from last_scene).
        scene_slugs: Set of all scene slugs available in this area.
        dimmed: Whether the scene is currently dimmed (raise/lower was used).
        triggered_by_motion: Whether this was triggered by a motion sensor.
        motion_override_ambient: Whether motion can override ambient scenes.
        holiday_mode: Current holiday mode ('none', 'christmas', 'halloween').
        night_mode: Whether night mode is enabled for the area.
        current_source: The activation source of the current scene. A
            moody scene counts as ambient only when ambience or a holiday
            change lit it.
    """
    # 1. Motion-triggered + lights already on → no-op
    #    Exception: motion_override_ambient when in ambient, a holiday's
    #    ambient scene or an ambience-owned moody scene, which steps up to
    #    the holiday
    in_ambient = (
        current_scene == "ambient"
        or current_scene in HOLIDAY_AMBIENT_SCENES
        or (current_scene in HOLIDAY_MOODY_SCENES and current_source in MOODY_AMBIENT_SOURCES)
    )
    if (
        triggered_by_motion
        and current_scene != "off"
        and (not in_ambient or not motion_override_ambient)
    ):
        return SceneAction.noop()

    # 2. If dimmed, restore current scene
    if dimmed:
        if current_scene in scene_slugs and current_scene != "off":
            return SceneAction.activate(current_scene)
        # Dimmed but invalid scene → use default
        return _default_sequence(scene_slugs, holiday_mode, night_mode)

    # 3. If off or manual → use default sequence
    if current_scene in ("off", "manual"):
        return _default_sequence(scene_slugs, holiday_mode, night_mode)

    # 4. If in night scene → cycle to non-night default (circadian/sun position)
    if current_scene == "night":
        return _non_night_default(scene_slugs)

    # 5. If in circadian → switch to inverted sun position (daylight/evening)
    if current_scene == "circadian" and "circadian" in scene_slugs:
        return SceneAction.sun_position_inverted()

    # 6. If daylight → evening, evening → daylight
    if current_scene == "daylight" and "evening" in scene_slugs:
        return SceneAction.activate("evening")
    if current_scene == "evening" and "daylight" in scene_slugs:
        return SceneAction.activate("daylight")

    # 7. If in a holiday scene → cycle to non-night default
    if current_scene in HOLIDAY_SCENES:
        return _non_night_default(scene_slugs)

    # 8. Default: holiday > night > circadian
    return _default_sequence(scene_slugs, holiday_mode, night_mode)


def determine_on_sequence_action(
    current_scene: str,
    scene_slugs: set[str],
    holiday_mode: str,
    on_sequence: list[str],
) -> SceneAction:
    """Determine the 'on' press for a remote with a ``buttons.on`` sequence.

    The active holiday scene comes first, then each scene in
    *on_sequence*, then the built-in rotation: circadian, the inverted sun
    position, then daylight and evening alternating. The schema keeps
    holiday, rotation and off slugs out of *on_sequence*. Night mode does
    not apply. Dimmed restores and motion never reach this function.
    """
    holiday_active = holiday_mode != "none" and holiday_mode in scene_slugs

    if current_scene in on_sequence:
        idx = on_sequence.index(current_scene)
        if idx + 1 < len(on_sequence):
            return SceneAction.activate(on_sequence[idx + 1])
        return _non_night_default(scene_slugs)

    # Built-in rotation once the sequence is done
    if current_scene == "circadian" and "circadian" in scene_slugs:
        return SceneAction.sun_position_inverted()
    if current_scene == "daylight" and "evening" in scene_slugs:
        return SceneAction.activate("evening")
    if current_scene == "evening" and "daylight" in scene_slugs:
        return SceneAction.activate("daylight")

    if holiday_active and current_scene != holiday_mode:
        return SceneAction.activate_holiday()
    return SceneAction.activate(on_sequence[0])


def determine_off_action(
    current_scene: str,
    source: str,
    ambient_zone_enabled: bool,
    area_ambience_enabled: bool,
    holiday_mode: str,
    ambient_scene_mode: str,
    has_ambient_scene: bool,
    holiday_ambient_slug: str,
    moody_target: str | None = None,
) -> SceneAction:
    """Determine what to do when 'off' is pressed.

    Source-aware (D7): ambient and holiday scenes that are ambience-owned
    go straight to off. With ambience active, a user-owned unsplit
    holiday scene falls back to literal ambient, a user-owned ambient
    scene turns off, and any other scene goes to the holiday's ambient
    scene or to ambient. An area with no ambient scene turns off instead
    of falling back to it.

    Args:
        current_scene: The area's current scene slug.
        source: The activation source of the CURRENT scene (not the off
            event). Used to distinguish user-owned from ambience-owned.
            String value matching ActivationSource enum values.
        ambient_zone_enabled: Whether the ambient zone toggle is on.
        area_ambience_enabled: Whether the area's ambience is enabled.
        holiday_mode: Current holiday mode.
        ambient_scene_mode: Value of input_select.ambient_scene.
        has_ambient_scene: Whether the area configures an ambient scene.
        holiday_ambient_slug: The scene playing the current holiday's
            ambient role in this area: ``<holiday>_ambient`` when the area
            defines it, otherwise the holiday itself.
        moody_target: Set while input_select.ambient_scene is moody and a
            holiday is on: the area's ``<holiday>_moody`` scene, or
            ``off_internal`` when it has none. None otherwise.
    """
    ambience_active = ambient_zone_enabled and area_ambience_enabled
    ambient_fallback = "ambient" if has_ambient_scene else "off_internal"

    # Already in an ambience-owned ambient/holiday state → off for real
    if current_scene in AMBIENCE_SCENES and source == "ambience":
        return SceneAction.activate("off_internal")

    if ambience_active and moody_target is not None:
        # A scene that already plays the ambient role turns off rather than
        # trading places with the moody scene.
        if (
            current_scene == "ambient"
            or current_scene in HOLIDAY_AMBIENT_SCENES
            or current_scene in HOLIDAY_MOODY_SCENES
            or moody_target == "off_internal"
        ):
            return SceneAction.activate("off_internal")
        return SceneAction.activate_ambience(moody_target)

    if ambience_active:
        # A user-owned holiday scene falls back to literal ambient, so off
        # does not relight the scene it is leaving. The current holiday's
        # scene in a split area goes on to its ambient scene below.
        if (
            current_scene in HOLIDAY_SCENES
            and holiday_ambient_scene(current_scene) != holiday_ambient_slug
        ):
            return SceneAction.activate(ambient_fallback)
        # A user-owned ambient scene turns off
        if current_scene == "ambient" or current_scene in HOLIDAY_AMBIENT_SCENES:
            return SceneAction.activate("off_internal")
        if ambient_scene_mode == "holiday" and holiday_mode != "none":
            return SceneAction.activate_holiday_ambient()
        return SceneAction.activate(ambient_fallback)

    return SceneAction.activate("off_internal")


def determine_off_fade_action(
    current_scene: str,
    source: str,
    ambient_zone_enabled: bool,
    area_ambience_enabled: bool,
    holiday_mode: str,
    ambient_scene_mode: str,
    has_ambient_scene: bool,
    holiday_ambient_slug: str,
    moody_target: str | None = None,
) -> SceneAction:
    """Determine what to do when fading off (motion/occupancy timer expired).

    Same logic as off but the controller will apply a transition duration.
    """
    return determine_off_action(
        current_scene,
        source,
        ambient_zone_enabled,
        area_ambience_enabled,
        holiday_mode,
        ambient_scene_mode,
        has_ambient_scene,
        holiday_ambient_slug,
        moody_target,
    )


def determine_favorite_action(
    current_scene: str,
    scene_slugs: set[str],
    holiday_mode: str,
) -> SceneAction:
    """Determine what to do when 'favorite' is pressed.

    Port of lighting_favorite.erb.yaml.
    Holiday (if not already on holiday) → night → holiday → night cycle.
    """
    if holiday_mode != "none" and current_scene not in HOLIDAY_SCENES:
        has_holiday = bool(HOLIDAY_SCENES & scene_slugs)
        if has_holiday:
            return SceneAction.activate_holiday()

    return SceneAction.activate("night")


def resolve_sun_position(daylight_enabled: bool) -> str:
    """Resolve sun position to a scene slug.

    Port of global_set_scene_by_sun_position.
    """
    return "daylight" if daylight_enabled else "evening"


def resolve_sun_position_inverted(daylight_enabled: bool) -> str:
    """Resolve inverted sun position to a scene slug.

    Port of global_set_scene_by_sun_position_inverted.
    """
    return "daylight" if not daylight_enabled else "evening"

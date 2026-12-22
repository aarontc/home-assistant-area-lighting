"""Event handlers for the Area Lighting integration.

Replaces all global automations by registering HA event/state listeners
and routing events to the appropriate AreaLightingController.
"""

from __future__ import annotations

import logging
import time
from itertools import pairwise
from typing import Any

from homeassistant.components.scene import DATA_COMPONENT as SCENE_COMPONENT
from homeassistant.const import (
    MAJOR_VERSION,
    MINOR_VERSION,
    STATE_OFF,
    STATE_ON,
    STATE_UNAVAILABLE,
    STATE_UNKNOWN,
)
from homeassistant.core import Event, HomeAssistant, callback
from homeassistant.helpers.event import (
    async_track_state_change_event,
)

from .animation import (
    brightness_in_range,
    point_on_animation_segment,
    target_color_xy,
    target_is_desaturated,
)
from .area_state import ActivationSource
from .const import (
    AMBIENT_SCENE_ENTITY,
    DOMAIN,
    HOLIDAY_MODE_ENTITY,
    MANUAL_DETECTION_GRACE_SECONDS,
    RECOVERED_OFF_RECHECK_SECONDS,
    SCENE_HEAL_WINDOW_SECONDS,
)
from .controller import AreaLightingController
from .models import AreaLightingConfig
from .motion_condition import evaluate_motion_condition
from .scene import AreaLightingScene

_LOGGER = logging.getLogger(__name__)


def _format_motion_condition(cond) -> str:
    """Produce a short human-readable description of a motion condition
    for log lines. Reads only the fields MotionLightCondition exposes.
    """
    parts: list[str] = []
    if cond.entity_ids:
        parts.append(f"entity_ids={list(cond.entity_ids)}")
    elif cond.entity_id:
        parts.append(f"entity_id={cond.entity_id}")
    if cond.aggregate:
        parts.append(f"aggregate={cond.aggregate}")
    if cond.attribute:
        parts.append(f"attribute={cond.attribute}")
    if cond.state is not None:
        parts.append(f"state={cond.state}")
    if cond.above is not None:
        parts.append(f"above={cond.above}")
    if cond.below is not None:
        parts.append(f"below={cond.below}")
    return " ".join(parts) if parts else "(empty)"


def _controllers(hass: HomeAssistant) -> dict[str, AreaLightingController]:
    return hass.data[DOMAIN]["controllers"]  # type: ignore[no-any-return]


_REPAIRS_ISSUE_ID = "missing_external_entities"
_LUTRON_REPAIRS_ISSUE_ID = "lutron_remotes_missing"


def _build_bootstrap_yaml(missing: set[str], zones: set[str]) -> str:
    """Generate a copy-pasteable YAML block for whichever helpers are missing."""
    input_select_lines: list[str] = []
    if "input_select.holiday_mode" in missing:
        input_select_lines.append(
            "  holiday_mode:\n"
            "    name: Holiday Mode\n"
            "    options: [none, christmas, halloween]\n"
            "    initial: none\n"
            "    icon: mdi:party-popper"
        )
    if "input_select.ambient_scene" in missing:
        input_select_lines.append(
            "  ambient_scene:\n"
            "    name: Ambient Scene\n"
            "    options: [ambient, holiday, moody]\n"
            "    initial: ambient"
        )

    input_boolean_lines: list[str] = []
    if "input_boolean.lighting_circadian_daylight_lights_enabled" in missing:
        input_boolean_lines.append(
            "  lighting_circadian_daylight_lights_enabled:\n"
            "    name: Circadian Daylight Lights Enabled"
        )
    for zone in sorted(zones):
        entity = f"input_boolean.lighting_{zone}_ambient"
        if entity in missing:
            input_boolean_lines.append(
                f"  lighting_{zone}_ambient:\n    name: {zone.title()} Ambient Zone"
            )

    blocks: list[str] = []
    if input_select_lines:
        blocks.append("input_select:\n" + "\n".join(input_select_lines))
    if input_boolean_lines:
        blocks.append("input_boolean:\n" + "\n".join(input_boolean_lines))

    return "\n\n".join(blocks) if blocks else "# (no YAML-creatable helpers missing)"


async def async_validate_external_entities(
    hass: HomeAssistant,
    config: AreaLightingConfig,
) -> list[str]:
    """Verify required external entities exist (D10).

    On failure: logs a single error, AND creates a persistent HA repairs
    issue containing a copy-paste YAML bootstrap block. On success:
    clears any previous repairs issue.

    Returns the list of missing entity IDs (empty on success).
    """
    from homeassistant.helpers import issue_registry as ir

    required: list[tuple[str, str]] = [
        (HOLIDAY_MODE_ENTITY, "global holiday mode (input_select)"),
        ("input_select.ambient_scene", "ambient scene mode (input_select)"),
        (
            "input_boolean.lighting_circadian_daylight_lights_enabled",
            "circadian sun-position proxy (input_boolean)",
        ),
    ]

    seen_zones: set[str] = set()
    for area in config.enabled_areas:
        if area.ambient_lighting_zone and area.ambient_lighting_zone not in seen_zones:
            seen_zones.add(area.ambient_lighting_zone)
            required.append(
                (
                    f"input_boolean.lighting_{area.ambient_lighting_zone}_ambient",
                    f"ambient zone toggle for zone '{area.ambient_lighting_zone}'",
                )
            )
        # A renamed or missing grouped light would silently get no
        # circadian updates, so report it.
        for group in area.circadian_groups:
            for light in area.all_lights:
                if light.circadian_group != group.name:
                    continue
                required.append(
                    (
                        light.id,
                        f"light assigned to circadian group {area.name}/{group.name}"
                        f" ({light.circadian_type or 'no type'})",
                    )
                )

    missing: list[str] = []
    missing_lines: list[str] = []
    seen: set[str] = set()
    for entity_id, description in required:
        if entity_id in seen:
            continue
        seen.add(entity_id)
        if hass.states.get(entity_id) is None:
            missing.append(entity_id)
            missing_lines.append(f"  - {entity_id}  ({description})")

    if missing:
        missing_set = set(missing)
        bootstrap_yaml = _build_bootstrap_yaml(missing_set, seen_zones)
        missing_list_text = "\n".join(missing_lines)

        _LOGGER.error(
            "area_lighting: %d required external entities are missing.\n"
            "These must exist in Home Assistant for the integration to "
            "function correctly:\n%s\n\n"
            "Copy-paste this into configuration.yaml (or a package file) "
            "to create the missing helpers:\n\n%s\n\n"
            "See custom_components/area_lighting/README.md "
            "'Required external entities' section for full setup instructions.",
            len(missing),
            missing_list_text,
            bootstrap_yaml,
        )

        ir.async_create_issue(
            hass,
            DOMAIN,
            _REPAIRS_ISSUE_ID,
            is_fixable=False,
            is_persistent=False,
            severity=ir.IssueSeverity.WARNING,
            translation_key=_REPAIRS_ISSUE_ID,
            translation_placeholders={
                "count": str(len(missing)),
                "missing_list": missing_list_text,
                "bootstrap_yaml": bootstrap_yaml,
            },
        )
    else:
        # All entities present → clear any previous issue
        ir.async_delete_issue(hass, DOMAIN, _REPAIRS_ISSUE_ID)

    return missing


async def async_validate_lutron_remotes(
    hass: HomeAssistant,
    config: AreaLightingConfig,
) -> list[str]:
    """Warn about configured Lutron remotes missing from the device registry."""
    from homeassistant.helpers import device_registry as dr
    from homeassistant.helpers import issue_registry as ir

    registry = dr.async_get(hass)
    # From 2026.9, looking up the id of a device that 2026.8 split returns
    # a synthesized composite device, but button events carry the id of the
    # device it was split into, so a composite match is still stale.
    skip_composites = (MAJOR_VERSION, MINOR_VERSION) >= (2026, 9)
    missing: list[str] = []
    missing_lines: list[str] = []
    for area in config.enabled_areas:
        if not area.event_handlers:
            continue
        for remote in area.lutron_remotes:
            device = (
                registry.async_get(remote.id, include_composite_devices=False)
                if skip_composites
                else registry.async_get(remote.id)
            )
            if device is None:
                missing.append(remote.id)
                missing_lines.append(f"  - {area.name}: {remote.name} ({remote.id})")

    if missing:
        remote_list = "\n".join(missing_lines)
        _LOGGER.warning(
            "area_lighting: %d Lutron remotes are missing from the device registry. "
            "Their button presses are being ignored:\n%s",
            len(missing),
            remote_list,
        )
        ir.async_create_issue(
            hass,
            DOMAIN,
            _LUTRON_REPAIRS_ISSUE_ID,
            is_fixable=False,
            is_persistent=False,
            severity=ir.IssueSeverity.WARNING,
            translation_key=_LUTRON_REPAIRS_ISSUE_ID,
            translation_placeholders={
                "count": str(len(missing)),
                "remote_list": remote_list,
            },
        )
    else:
        ir.async_delete_issue(hass, DOMAIN, _LUTRON_REPAIRS_ISSUE_ID)

    return missing


async def async_setup_event_handlers(hass: HomeAssistant, config: AreaLightingConfig) -> list:
    """Register all event listeners for `config`. Returns list of unsub callbacks."""
    unsubs: list = []
    controllers = _controllers(hass)

    # ── Scene activation tracking (replaces global_last_scene_updater) ──
    unsubs.append(hass.bus.async_listen("call_service", _make_scene_tracker(hass, config)))

    # ── Per-area listeners ──────────────────────────────────────────────
    for area in config.enabled_areas:
        if not area.event_handlers:
            continue
        ctrl = controllers.get(area.id)
        if not ctrl:
            continue

        all_light_ids = [light.id for light in area.all_lights]

        # Lights-off detection — track individual lights; the handler
        # aggregates to "all off" itself.
        if all_light_ids:
            unsubs.append(
                async_track_state_change_event(
                    hass,
                    all_light_ids,
                    _make_lights_off_handler(hass, ctrl),
                )
            )

            # Manual light detection — exclude cluster aggregates.
            # Clusters (Hue Zone-style groups) echo their members' state;
            # any real user adjustment reaches the member lights, which
            # trigger manual detection themselves. Scenes target individual
            # members, so clusters never appear in _active_scene_targets —
            # subscribing to them would trip false positives on every
            # out-of-grace aggregate update.
            manual_light_ids = [light.id for light in area.lights]
            if manual_light_ids:
                unsubs.append(
                    async_track_state_change_event(
                        hass,
                        manual_light_ids,
                        _make_manual_detection_handler(hass, ctrl),
                    )
                )

        if area.light_sync_entity_ids:
            unsubs.append(
                async_track_state_change_event(
                    hass,
                    area.light_sync_entity_ids,
                    _make_light_sync_handler(ctrl),
                )
            )

        # Motion sensors
        if area.has_motion_lighting and area.motion_light_motion_sensor_ids:
            unsubs.append(
                async_track_state_change_event(
                    hass,
                    area.motion_light_motion_sensor_ids,
                    _make_motion_handler(hass, ctrl, area),
                )
            )

        # Occupancy sensors
        if area.has_occupancy_lighting and area.occupancy_light_sensor_ids:
            unsubs.append(
                async_track_state_change_event(
                    hass,
                    area.occupancy_light_sensor_ids,
                    _make_occupancy_handler(ctrl),
                )
            )
            # Track individual lights for occupancy timer management
            if all_light_ids:
                unsubs.append(
                    async_track_state_change_event(
                        hass,
                        all_light_ids,
                        _make_occupancy_light_handler(hass, ctrl),
                    )
                )

    # ── Ambient zone listeners ──────────────────────────────────────────
    ambient_entities = set()
    for area in config.enabled_areas:
        if area.event_handlers and area.ambient_lighting_zone:
            ambient_entities.add(f"input_boolean.lighting_{area.ambient_lighting_zone}_ambient")
    if ambient_entities:
        unsubs.append(
            async_track_state_change_event(
                hass,
                list(ambient_entities),
                _make_ambient_zone_handler(hass, config),
            )
        )

    # ── Holiday mode listener ───────────────────────────────────────────
    unsubs.append(
        async_track_state_change_event(
            hass,
            [HOLIDAY_MODE_ENTITY],
            _make_holiday_handler(hass, config),
        )
    )

    # ── Ambient scene mode listener ─────────────────────────────────────
    unsubs.append(
        async_track_state_change_event(
            hass,
            [AMBIENT_SCENE_ENTITY],
            _make_ambient_scene_handler(hass, config),
        )
    )

    # ── Remote event listener ───────────────────────────────────────────
    unsubs.append(
        hass.bus.async_listen(
            "lutron_caseta_button_event",
            _make_remote_handler(hass, config),
        )
    )

    return unsubs


# ── Scene activation tracking ──────────────────────────────────────────


def _make_scene_tracker(hass: HomeAssistant, config: AreaLightingConfig):
    """Track scene.turn_on calls to update last_scene."""

    @callback
    def _handler(event: Event) -> None:
        if event.data.get("domain") != "scene" or event.data.get("service") != "turn_on":
            return

        service_data = event.data.get("service_data", {})
        raw = service_data.get("entity_id", "")
        # scene.turn_on accepts a single entity_id or a list (HA normalizes
        # `target.entity_id: [...]` into service_data.entity_id). Dispatch
        # to every targeted area — taking only the first would leave
        # subsequent areas' state machines stuck in `off` while the scenes'
        # async_activate still physically turned their lights on.
        entity_ids = [raw] if isinstance(raw, str) else list(raw)

        controllers = _controllers(hass)
        # Look the ids up among the live scene entities instead of parsing
        # them, so a renamed scene is still tracked and a scene a reload
        # removed is not.
        component = hass.data.get(SCENE_COMPONENT)
        if component is None:
            return

        for entity_id in entity_ids:
            entity = component.get_entity(entity_id)
            # A behavioral scene (off, circadian) calls a controller method
            # that commits its own state, and lighting_off decides from the
            # state as it was before the call, so it is not tracked here.
            if not isinstance(entity, AreaLightingScene):
                continue
            scene_slug = entity._scene_cfg.slug
            area_id = entity._area.id
            if (ctrl := controllers.get(area_id)) is None:
                continue
            _LOGGER.debug(
                "Area %s: scene_activated entity=%s slug=%s",
                area_id,
                entity_id,
                scene_slug,
            )
            hass.async_create_task(
                ctrl.handle_scene_activated(scene_slug, service_data.get("transition"))
            )

    return _handler


# ── Lights-off detection ───────────────────────────────────────────────


def _make_lights_off_handler(hass: HomeAssistant, ctrl: AreaLightingController):
    """Detect 'all lights in the area are now off' without relying on any
    pre-existing light group entity.

    Subscribed to every individual light in the area. On each off event,
    we check whether the remaining lights are ALL off (or unavailable);
    only then do we fire the all-off handler.
    """

    @callback
    def _handler(event: Event) -> None:
        new_state = event.data.get("new_state")
        if not new_state or new_state.state != STATE_OFF:
            return
        # The Hue bridge restores a light sync's lights to their state from
        # before the stream, which is not the scene picked since.
        if ctrl._alert_active or ctrl.light_sync_active:
            return
        # Any light turning off → check if all lights are now off.
        if not ctrl.all_lights_off():
            return
        # A light that was not on before was not turned off just now. One back
        # from unavailable may read off only until its device reports.
        old_state = event.data.get("old_state")
        if old_state is None or old_state.state != STATE_ON:
            recovered = old_state is None or old_state.state != STATE_OFF
            if recovered or not ctrl.lights_off_recheck_pending:
                ctrl.recheck_lights_off_at(time.monotonic() + RECOVERED_OFF_RECHECK_SECONDS)
            return
        # Lights the scene just turned on may not have reported on yet.
        if (settle_at := ctrl.lights_settling_until()) is not None:
            ctrl.recheck_lights_off_at(settle_at)
            return
        ctrl.hass.async_create_task(ctrl.handle_lights_all_off())

    return _handler


# ── Manual light detection ─────────────────────────────────────────────


def _make_manual_detection_handler(hass: HomeAssistant, ctrl: AreaLightingController):
    """Handle light state change events for manual detection.

    Compares incoming HA state updates against the active scene's
    target states. Only fires a manual transition when a light's
    attributes diverge from what the scene instructed — late Hue
    bridge reports that converge toward the target are not overrides.

    A short grace window after scene transitions still protects
    against intermediate states (e.g., a Hue bulb briefly reporting
    old brightness before reaching the new target).
    """
    import time as _time

    area_id = ctrl.area.id

    def _skip(reason: str, entity_id: str) -> None:
        _LOGGER.debug(
            "Area %s: manual detection skipped reason=%s entity=%s",
            area_id,
            reason,
            entity_id,
        )

    @callback
    def _handler(event: Event) -> None:
        new_state = event.data.get("new_state")
        old_state = event.data.get("old_state")
        if not new_state or not old_state:
            return

        entity_id = new_state.entity_id
        target = ctrl._active_scene_targets.get(entity_id)
        animation_from = target.get("animation_from") if target is not None else None

        if new_state.state != STATE_ON and not (
            new_state.state == STATE_OFF and animation_from is not None
        ):
            _skip("new state not on", entity_id)
            return

        if ctrl.current_scene == "manual":
            _skip("already manual", entity_id)
            return

        if not ctrl.reconciled:
            _skip("starting up", entity_id)
            return

        if ctrl.light_sync_active or ctrl.light_streaming(entity_id):
            _skip("light sync active", entity_id)
            return

        # While the area is dimmed, brightness divergence is expected
        # (raise/lower stepping), so detection is suppressed. Exception:
        # this bulb was forced off — its active target is off, or it is in
        # the demand-response shed set (circadian activation clears the
        # target map, so a shed bulb may carry no target at all) — and it
        # now reports on. A brightness step never relights an off bulb, so
        # that is a genuine manual override and detection must proceed
        # (the latch below forces past the dimmed guard).
        dimmed_off_target_override = False
        if ctrl.dimmed:
            target = ctrl._active_scene_targets.get(entity_id)
            has_off_target = target is not None and target.get("state") == "off"
            if not has_off_target and entity_id not in ctrl.dr_shed_ids:
                _skip("dimmed (raise/lower in progress)", entity_id)
                return
            dimmed_off_target_override = True

        if ctrl._state.is_off:
            _skip("area state is off", entity_id)
            return

        # While the area is circadian, light updates are driven by the
        # circadian adjuster, so detection is normally skipped entirely.
        # Exception: a demand-response-shed bulb is NOT circadian-driven
        # (it was forced off), so an on-report for it (all events past
        # the STATE_ON gate above are on-reports) is a genuine manual
        # relight and detection must proceed.
        if ctrl._state.is_circadian and entity_id not in ctrl.dr_shed_ids:
            _skip("area state is circadian", entity_id)
            return

        # The adjuster also drives a visual scene's circadian lights. The
        # scene's static lights are still checked, and so is a shed circadian
        # light, which drops out of the set.
        if entity_id in ctrl._circadian_scene_light_ids():
            _skip("circadian light in the active scene", entity_id)
            return

        if ctrl._alert_active:
            _skip("alert pattern active", entity_id)
            return

        # Lights in the active scene's group_exclude are not managed by the
        # scene at all (they carry no target), so their state changes are
        # never overrides of it.
        if ctrl.is_group_excluded(entity_id):
            _skip("group_exclude for active scene", entity_id)
            return

        # Grace period: ignore all events in the window immediately
        # after a scene transition (covers intermediate Hue states
        # like old-brightness-before-new-target).
        last_change = ctrl._state.last_scene_change_monotonic
        if last_change is not None:
            age = _time.monotonic() - last_change
            if age < MANUAL_DETECTION_GRACE_SECONDS:
                _skip(
                    f"within grace window ({age:.1f}s < {MANUAL_DETECTION_GRACE_SECONDS}s)",
                    entity_id,
                )
                return

        if target is not None and animation_from is not None:
            if new_state.state == STATE_OFF and ctrl.all_lights_off():
                _skip("all lights off", entity_id)
                return
            endpoints = [animation_from, target]
            commanded_at = target.get("commanded_at")
            animation_age = _time.monotonic() - commanded_at if commanded_at is not None else None
            fade_window = (target.get("transition") or 0.0) + MANUAL_DETECTION_GRACE_SECONDS
            # A recovering bulb or one whose target is off keeps the strict rule,
            # so self-heal and the off checks behave as before.
            may_relax = (
                old_state.state not in (STATE_UNAVAILABLE, STATE_UNKNOWN)
                and target.get("state") != "off"
            )
            relaxed_color = (
                may_relax
                and animation_age is not None
                and 0 <= animation_age < fade_window
                and (target_is_desaturated(animation_from) or target_is_desaturated(target))
            )
            if (
                (previous := target.get("animation_from_previous")) is not None
                and animation_age is not None
                and animation_age < MANUAL_DETECTION_GRACE_SECONDS
            ):
                endpoints.insert(0, previous)
                relaxed_color = relaxed_color or (
                    may_relax
                    and animation_age >= 0
                    and (target_is_desaturated(previous) or target_is_desaturated(animation_from))
                )
            coordinates = [
                xy for endpoint in endpoints if (xy := target_color_xy(endpoint)) is not None
            ]
            actual_xy = new_state.attributes.get("xy_color")
            if relaxed_color or (actual_xy is not None and len(coordinates) == len(endpoints)):
                matches_animation = (
                    new_state.state == STATE_ON
                    and brightness_in_range(
                        new_state.attributes.get("brightness"),
                        *(endpoint.get("brightness") for endpoint in endpoints),
                    )
                    and (
                        relaxed_color
                        or any(
                            point_on_animation_segment(actual_xy, start, end)
                            for start, end in pairwise(coordinates)
                        )
                    )
                )
            else:
                matches_animation = any(
                    ctrl.state_matches_scene_target(entity_id, new_state, endpoint)
                    for endpoint in endpoints
                )
            if matches_animation:
                _skip("matches animation fade", entity_id)
                return
            if old_state.state in (STATE_UNAVAILABLE, STATE_UNKNOWN):
                if ctrl.scene_self_heal_enabled:
                    hass.async_create_task(ctrl.handle_scene_drift_reassert(entity_id, "recovery"))
                else:
                    _skip("animation recovery", entity_id)
                return
        elif target is not None:
            # Static scene reports may still be settling toward their target.
            commanded_at = target.get("commanded_at")
            transition = target.get("transition")
            if commanded_at is not None and transition is not None:
                age = _time.monotonic() - commanded_at
                window = transition + MANUAL_DETECTION_GRACE_SECONDS
                if age < window:
                    _skip(
                        f"transition in progress ({age:.1f}s < {window:.1f}s)",
                        entity_id,
                    )
                    return

        # Compare against scene targets: if the light's current state
        # matches what the scene instructed, this is a late bridge
        # report or convergence, not a manual override.
        if animation_from is None and ctrl.state_matches_scene_target(entity_id, new_state):
            _skip("matches scene target", entity_id)
            return

        # Past grace + transition windows AND diverges from the target.
        # Self-healing: classify as a glitch (auto-heal) vs a genuine manual
        # change. A glitch is either a recovery from unavailable/unknown, or a
        # sudden jump within SCENE_HEAL_WINDOW_SECONDS after this bulb's own
        # commanded settle point. Everything else is a real manual override.
        if ctrl.scene_self_heal_enabled:
            target = ctrl._active_scene_targets.get(entity_id)
            if target is not None:
                is_recovery = old_state.state in (STATE_UNAVAILABLE, STATE_UNKNOWN)
                in_glitch_window = False
                commanded_at = target.get("commanded_at")
                if commanded_at is not None and animation_from is None:
                    transition = target.get("transition") or 0.0
                    age = _time.monotonic() - commanded_at
                    settle = transition + MANUAL_DETECTION_GRACE_SECONDS
                    in_glitch_window = age <= settle + SCENE_HEAL_WINDOW_SECONDS
                if is_recovery or in_glitch_window:
                    reason = "recovery" if is_recovery else "glitch_window"
                    hass.async_create_task(ctrl.handle_scene_drift_reassert(entity_id, reason))
                    return

        _LOGGER.info(
            "Area %s: manual detection fired entity=%s",
            area_id,
            entity_id,
        )
        hass.async_create_task(
            ctrl.handle_manual_light_change(force_when_dimmed=dimmed_off_target_override)
        )

    return _handler


def _make_light_sync_handler(ctrl: AreaLightingController):
    """Tell the controller when a light sync entity stops being on."""

    @callback
    def _handler(event: Event) -> None:
        old_state = event.data.get("old_state")
        new_state = event.data.get("new_state")
        was_on = old_state is not None and old_state.state == STATE_ON
        if was_on and (new_state is None or new_state.state != STATE_ON):
            ctrl.handle_light_sync_ended()

    return _handler


# ── Motion handling ────────────────────────────────────────────────────


def motion_may_light(hass: HomeAssistant, ctrl: AreaLightingController) -> bool:
    """Whether motion may light the area now: the global and area switches,
    ownership, and the area's motion conditions."""
    toggles = hass.data.get(DOMAIN, {}).get("global")
    if toggles is not None and not toggles.motion_lights_enabled:
        return False

    # Area motion enabled
    if not ctrl.motion_light_enabled:
        return False

    # Gate by ownership: motion may activate lighting when the area
    # is OFF, or retrigger an existing motion-owned scene (so the
    # timer countdown resets). It MUST NOT hijack a user-owned
    # scene — pressing evening on the remote should not get
    # auto-faded by some passing motion.
    #
    # motion_override_ambient widens the set of "overridable"
    # scenes to include the ambient-like ones.
    source_is_motion = ctrl._state.source == ActivationSource.MOTION
    if ctrl.motion_override_ambient:
        # Allow from off, motion-owned scenes, AND ambient-like
        if not (ctrl.current_scene == "off" or source_is_motion or ctrl.is_ambient_like):
            return False
    else:
        if not (ctrl.current_scene == "off" or source_is_motion):
            return False

    # Area-specific conditions
    for cond in ctrl.area.motion_light_conditions:
        passed = evaluate_motion_condition(cond, hass.states.get)
        if _LOGGER.isEnabledFor(logging.DEBUG):
            _LOGGER.debug(
                "Area %s: motion_condition %s → %s",
                ctrl.area.id,
                _format_motion_condition(cond),
                "pass" if passed else "fail",
            )
        if not passed:
            return False

    return True


def _make_motion_handler(hass: HomeAssistant, ctrl: AreaLightingController, area):
    """Handle motion sensor state changes."""

    @callback
    def _handler(event: Event) -> None:
        new_state = event.data.get("new_state")
        old_state = event.data.get("old_state")
        if not new_state or not old_state:
            return

        entity_id = new_state.entity_id
        _LOGGER.debug(
            "Area %s: motion sensor %s %s→%s",
            ctrl.area.id,
            entity_id,
            old_state.state,
            new_state.state,
        )

        if new_state.state == STATE_ON and old_state.state != STATE_ON:
            if motion_may_light(hass, ctrl):
                hass.async_create_task(ctrl.handle_motion_on())
        elif new_state.state != STATE_ON and old_state.state == STATE_ON:
            # Motion transitioned OFF (or to unknown/unavailable from ON).
            # We consider the area "motion-ended" when NO sensor is
            # actively reporting 'on' — unavailable/unknown/None states
            # count as 'not reporting motion', otherwise one flaky
            # sensor would block the timer from ever starting.
            any_on = any(
                (s := hass.states.get(sid)) is not None and s.state == STATE_ON
                for sid in area.motion_light_motion_sensor_ids
            )
            if not any_on:
                hass.async_create_task(ctrl.handle_motion_off())

    return _handler


# ── Occupancy handling ─────────────────────────────────────────────────


def _make_occupancy_handler(ctrl: AreaLightingController):
    @callback
    def _handler(event: Event) -> None:
        new_state = event.data.get("new_state")
        old_state = event.data.get("old_state")
        if not new_state or not old_state:
            return

        entity_id = new_state.entity_id
        _LOGGER.debug(
            "Area %s: occupancy sensor %s %s→%s",
            ctrl.area.id,
            entity_id,
            old_state.state,
            new_state.state,
        )

        if new_state.state == STATE_ON and old_state.state != STATE_ON:
            ctrl.hass.async_create_task(ctrl.handle_occupancy_on())
        elif new_state.state != STATE_ON and old_state.state == STATE_ON:
            # Same unavailable/unknown tolerance as the motion handler:
            # "no sensor is reporting on" is the trigger.
            any_on = any(
                (s := ctrl.hass.states.get(sid)) is not None and s.state == STATE_ON
                for sid in (ctrl.area.occupancy_light_sensor_ids or [])
            )
            if not any_on:
                ctrl.hass.async_create_task(ctrl.handle_occupancy_off())

    return _handler


def _make_occupancy_light_handler(hass: HomeAssistant, ctrl: AreaLightingController):
    """Track aggregate on/off transitions of the area's lights without
    relying on any pre-existing light group entity.

    Uses a closure-local flag to remember whether the aggregate was
    previously on; fires occupancy_lights_on/off only on edges.
    """
    area = ctrl.area

    def _any_on() -> bool:
        for light in area.all_lights:
            st = hass.states.get(light.id)
            if st is not None and st.state == STATE_ON:
                return True
        return False

    state = {"was_on": _any_on()}

    @callback
    def _handler(event: Event) -> None:
        if ctrl._alert_active:
            return
        is_on = _any_on()
        if is_on == state["was_on"]:
            return
        state["was_on"] = is_on
        if is_on:
            ctrl.hass.async_create_task(ctrl.handle_occupancy_lights_on())
        else:
            ctrl.hass.async_create_task(ctrl.handle_occupancy_lights_off())

    return _handler


# ── Ambient zone handling ──────────────────────────────────────────────


def _make_ambient_zone_handler(hass: HomeAssistant, config: AreaLightingConfig):
    @callback
    def _handler(event: Event) -> None:
        new_state = event.data.get("new_state")
        old_state = event.data.get("old_state")
        if not new_state or not old_state:
            return

        entity_id = new_state.entity_id
        # Extract zone name: input_boolean.lighting_{zone}_ambient
        zone = entity_id.removeprefix("input_boolean.lighting_").removesuffix("_ambient")
        _LOGGER.debug(
            "ambient_zone %s %s→%s",
            zone,
            old_state.state,
            new_state.state,
        )

        controllers = _controllers(hass)
        for area in config.enabled_areas:
            if not area.event_handlers or area.ambient_lighting_zone != zone:
                continue
            ctrl = controllers.get(area.id)
            if not ctrl or not ctrl.ambience_enabled:
                continue

            if new_state.state == STATE_ON and old_state.state != STATE_ON:
                hass.async_create_task(ctrl.handle_ambient_enabled())
            elif new_state.state == STATE_OFF and old_state.state != STATE_OFF:
                hass.async_create_task(ctrl.handle_ambient_disabled())

    return _handler


# ── Ambient scene mode handling ────────────────────────────────────────


def _make_ambient_scene_handler(hass: HomeAssistant, config: AreaLightingConfig):
    @callback
    def _handler(event: Event) -> None:
        new_state = event.data.get("new_state")
        old_state = event.data.get("old_state")
        # A restore at startup or an input_select.reload is not a change.
        if not new_state or not old_state or new_state.state == old_state.state:
            return
        invalid = (STATE_UNKNOWN, STATE_UNAVAILABLE)
        if old_state.state in invalid or new_state.state in invalid:
            return
        _LOGGER.debug("ambient_scene %s→%s", old_state.state, new_state.state)
        controllers = _controllers(hass)
        for area in config.enabled_areas:
            if not area.event_handlers:
                continue
            ctrl = controllers.get(area.id)
            if ctrl:
                hass.async_create_task(ctrl.handle_ambient_scene_changed(old_state.state))

    return _handler


# ── Holiday mode handling ──────────────────────────────────────────────


def _make_holiday_handler(hass: HomeAssistant, config: AreaLightingConfig):
    @callback
    def _handler(event: Event) -> None:
        new_state = event.data.get("new_state")
        if not new_state:
            return

        mode = new_state.state
        _LOGGER.debug("holiday_mode changed to %s", mode)
        controllers = _controllers(hass)
        for area in config.enabled_areas:
            if not area.event_handlers or not area.has_holiday_scenes:
                continue
            ctrl = controllers.get(area.id)
            if ctrl:
                hass.async_create_task(ctrl.handle_holiday_changed(mode))

    return _handler


# ── Remote handling ────────────────────────────────────────────────────

# Maps Lutron Caseta `button_type` field values to our internal button slugs.
# Reference: homeassistant.components.lutron_caseta emits events with a
# `button_type` of "on"/"off"/"raise"/"lower"/"stop" (Pico scene button).
LUTRON_BUTTON_MAP = {
    "on": "on",
    "off": "off",
    "raise": "raise",
    "lower": "lower",
    "stop": "favorite",
}

# Only react to press events — release and multi_tap would double-fire.
LUTRON_ACTION_PRESS = "press"


def _make_remote_handler(hass: HomeAssistant, config: AreaLightingConfig):
    """Handle Lutron Caseta button events."""

    # Build a lookup: device_id → (area_id, remote_config)
    device_map: dict[str, list[tuple[str, Any]]] = {}
    for area in config.enabled_areas:
        if not area.event_handlers:
            continue
        for remote in area.lutron_remotes:
            device_map.setdefault(remote.id, []).append((area.id, remote))

    @callback
    def _handler(event: Event) -> None:
        # Only react to 'press' — not 'release' or 'multi_tap' — otherwise
        # each button invocation fires twice.
        if event.data.get("action") != LUTRON_ACTION_PRESS:
            return

        device_id = event.data.get("device_id", "")
        button_type = event.data.get("button_type", "")
        button_slug = LUTRON_BUTTON_MAP.get(button_type)

        matches = device_map.get(device_id, [])

        if not button_slug:
            # Unknown button types are rare and worth surfacing at INFO
            # (visible without enabling DEBUG). Include area/remote for
            # context when the device is one of ours.
            if matches:
                for area_id, remote in matches:
                    _LOGGER.info(
                        "Area %s: unknown Lutron button_type=%s remote=%s device=%s",
                        area_id,
                        button_type,
                        remote.name,
                        device_id,
                    )
            else:
                _LOGGER.info(
                    "Unknown Lutron button_type=%s from unregistered device=%s",
                    button_type,
                    device_id,
                )
            return

        if not matches:
            return

        controllers = _controllers(hass)
        for area_id, remote in matches:
            _LOGGER.debug(
                "Area %s: remote button=%s remote=%s device=%s",
                area_id,
                button_slug,
                remote.name,
                device_id,
            )
            ctrl = controllers.get(area_id)
            if not ctrl:
                continue

            if button_slug == "favorite":
                cycle = remote.favorite_cycle or None
                hass.async_create_task(ctrl.lighting_favorite(favorite_cycle=cycle))
            elif button_slug == "on" and remote.on_sequence:
                hass.async_create_task(ctrl.lighting_on(on_sequence=remote.on_sequence))
            else:
                method = {
                    "on": ctrl.lighting_on,
                    "off": ctrl.lighting_off,
                    "raise": ctrl.lighting_raise,
                    "lower": ctrl.lighting_lower,
                }.get(button_slug)
                if method:
                    hass.async_create_task(method())

            # Handle additional actions
            for svc_call in remote.additional_actions.get(button_slug, []):
                service = svc_call.get("service", "")
                data = svc_call.get("data", {})
                target = svc_call.get("target", {})
                if service:
                    _LOGGER.debug(
                        "Area %s: remote additional_action service=%s data=%s target=%s",
                        area_id,
                        service,
                        data,
                        target,
                    )
                    domain, svc = service.split(".", 1)
                    call_data = {**data, **target}
                    hass.async_create_task(hass.services.async_call(domain, svc, call_data))

    return _handler

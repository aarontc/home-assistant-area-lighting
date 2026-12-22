"""Area Lighting Controller - per-area state machine and action methods."""

from __future__ import annotations

import asyncio
import logging
import math
import time
from collections.abc import Awaitable, Callable, Iterable, Mapping
from datetime import datetime
from typing import Any, NamedTuple

from homeassistant.components.light import DATA_COMPONENT as LIGHT_COMPONENT
from homeassistant.const import STATE_OFF, STATE_ON
from homeassistant.core import Event, EventStateChangedData, HomeAssistant, State, callback
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.event import (
    async_track_point_in_utc_time,
    async_track_state_change_event,
)
from homeassistant.util import color as color_util
from homeassistant.util import dt as dt_util

from . import circadian
from .animation import (
    COLOR_KEYS,
    animated_light_ids,
    build_step_targets,
    clamp_to_gamut,
    step_number,
)
from .area_state import (
    ActivationSource,
    AreaState,
)
from .circadian_clock import CircadianValues
from .circadian_kelvin_router import (
    CircadianKelvinRouter,
    select_route,
)
from .const import (
    AMBIENT_SCENE_ENTITY,
    AMBIENT_SCENE_MODE_HOLIDAY,
    AMBIENT_SCENE_MODE_MOODY,
    AMBIENT_ZONE_ENTITY_PREFIX,
    AMBIENT_ZONE_ENTITY_SUFFIX,
    BRIGHTNESS_STEP_DEFAULT,
    BRIGHTNESS_STEP_LOCK_TIMEOUT_SECONDS,
    BRIGHTNESS_STEP_REPORT_GRACE_SECONDS,
    CIRCADIAN_COMMAND_ECHO_SECONDS,
    CIRCADIAN_DAYLIGHT_ENABLED_ENTITY,
    CIRCADIAN_INITIAL_TRANSITION_SECONDS,
    CIRCADIAN_SETTLE_SECONDS,
    DEFAULT_ON_TRANSITION_SECONDS,
    DOMAIN,
    HOLIDAY_AMBIENT_SCENES,
    HOLIDAY_MODE_ENTITY,
    HOLIDAY_MODE_NONE,
    HOLIDAY_MOODY_SCENES,
    HOLIDAY_SCENES,
    MANUAL_DETECTION_GRACE_SECONDS,
    RECOVERED_OFF_RECHECK_SECONDS,
    SCENE_CIRCADIAN,
    SCENE_DRIFT_ISSUE_ID,
    SCENE_HEAL_ATTEMPT_WINDOW_SECONDS,
    SCENE_HEAL_MAX_ATTEMPTS,
    SCENE_OFF_INTERNAL,
    SIGNAL_CIRCADIAN_TICK,
)
from .demand_response import apply_demand_response, demand_response_shed_ids
from .light_targets import light_turn_on_data
from .models import (
    AnimationConfig,
    AreaConfig,
    AreaLightingConfig,
    CircadianKelvinRoutesConfig,
    LightConfig,
    SceneConfig,
)
from .scene_machine import (
    AMBIENCE_ACTIONS,
    ActionType,
    SceneAction,
    determine_favorite_action,
    determine_off_action,
    determine_off_fade_action,
    determine_on_action,
    determine_on_sequence_action,
    resolve_sun_position,
    resolve_sun_position_inverted,
)
from .timer_manager import TimerHandle, parse_duration_to_seconds

_LOGGER = logging.getLogger(__name__)

# Sources that mean a person acted: a remote press, the app, a scene or a
# service call. See _manual_takeover.
MANUAL_SOURCES = frozenset({ActivationSource.USER, ActivationSource.REMOTE})


class _LinkedActivation(NamedTuple):
    """A remote scene that linked motion resolved, and what it read to decide."""

    remote_area_id: str
    remote_scene: str
    resolved_from: str
    remote_activation_seq: int


class _BrightnessStep(NamedTuple):
    """A raise/lower step sent to one bulb."""

    # Levels the steps since the bulb last reported something new replaced.
    replaced: frozenset[int | None]
    level: int
    sent_at: float
    # The area's _activation_seq when sent. Any activation since replaces
    # the bulb's level, so the step no longer describes it.
    activation_seq: int


class AreaLightingController:
    """State machine and action handler for a single area."""

    def __init__(
        self,
        hass: HomeAssistant,
        area: AreaConfig,
        global_config: AreaLightingConfig,
    ) -> None:
        self.hass = hass
        self.area = area
        self._global_config = global_config
        self._scene_self_heal: bool = global_config.scene_self_heal

        # First-class state machine
        self._state = AreaState()

        # User-toggle state (orthogonal to lighting state machine)
        self._motion_light_enabled: bool = False
        self._ambience_enabled: bool = True
        self._night_mode: bool = False
        self._motion_override_ambient: bool = True
        self._occupancy_timeout_enabled: bool = True
        self._alert_active: bool = False
        self._state_was_persisted: bool = False
        # Set by shutdown(). A closed controller saves nothing and arms nothing.
        self._closed: bool = False
        # Fadeout durations, split (T19):
        # - manual_fadeout_seconds: used by lighting_off (remote off
        #   button, off-scene activation)
        # - motion_fadeout_seconds: used by motion timer expiry AND
        #   occupancy timer expiry (shared)
        self._manual_fadeout_seconds: float = 1.5
        self._motion_fadeout_seconds: float = 60.0
        # Most recent motion sensor event kind: "motion_on" | "motion_off" | None
        # Exposed in diagnostic_snapshot so users can see at a glance
        # whether the event handler is firing on their motion events.
        self._last_motion_event: str | None = None
        # Counts handle_motion_on calls, so a motion timer callback can tell
        # that motion came back while it awaited.
        self._motion_on_seq: int = 0
        # Bumped by _manual_takeover, so a motion timer callback can tell
        # that someone took the area over while it awaited.
        self._takeover_seq: int = 0
        # One event per running alert. A manual action sets them, which
        # stops each alert where it is.
        self._alert_cancels: set[asyncio.Event] = set()
        # A recheck for an all-off report that arrived while lights the
        # scene turned on were still settling, and the activation claim it
        # was scheduled under.
        self._lights_off_recheck_handle: asyncio.TimerHandle | None = None
        self._lights_off_recheck_seq: int = 0

        # Timer durations — user-tunable via number entities. Initialized
        # from the area config at construction; the user can change them
        # later via number.{area.id}_{motion,occupancy}[_night]_timeout_minutes
        # and the new value takes effect on the next timer start().
        self._motion_off_duration_seconds: float = parse_duration_to_seconds(
            area.motion_light_timer_durations.get("off", "00:08:00")
        )
        self._motion_night_off_duration_seconds: float = parse_duration_to_seconds(
            area.motion_light_timer_durations.get("night_off", "00:05:00")
        )
        self._occupancy_off_duration_seconds: float = parse_duration_to_seconds(
            area.occupancy_light_timer_durations.get("off", "00:30:00")
        )
        # Night occupancy: fall back to normal occupancy if not configured.
        night_occ_raw = area.occupancy_light_timer_durations.get("night_off")
        self._occupancy_night_off_duration_seconds: float = (
            parse_duration_to_seconds(night_occ_raw)
            if night_occ_raw
            else self._occupancy_off_duration_seconds
        )

        self._motion_timer = TimerHandle(
            hass,
            f"{area.id}_motion_off",
            self._motion_off_duration_seconds,
            self._on_motion_timer,
        )
        self._motion_night_timer = TimerHandle(
            hass,
            f"{area.id}_motion_night_off",
            self._motion_night_off_duration_seconds,
            self._on_motion_timer,
        )
        self._occupancy_timer = TimerHandle(
            hass,
            f"{area.id}_occupancy_off",
            self._occupancy_off_duration_seconds,
            self._on_occupancy_timer,
        )

        # Linked motion state: tracks which remote scenes were activated
        # so cleanup knows what to restore. Maps remote_area_id to the
        # scene slug and a claim number, which tells a re-link of the same
        # scene apart from the entry a running cleanup is processing.
        self._linked_activated_scenes: dict[str, tuple[str, int]] = {}
        self._linked_claim_seq: int = 0

        # Callbacks for entity state updates
        self._state_listeners: list = []

        # Resolved per-light target states for the active scene.
        # Populated by _activate_scene; used by manual detection to compare
        # incoming HA state updates against what the scene instructed.
        self._active_scene_targets: dict[str, dict] = {}

        # Entity ids of individual lights the current activation shed for
        # demand response (empty when DR is inactive). Read by the kelvin
        # router; surfaced in diagnostics.
        self._dr_shed_ids: frozenset[str] = frozenset()

        # Monotonic activation claim. _activate_scene has no lock, so a slow
        # activation can still be applying when a newer one starts; the late
        # resumer compares this to decide whether it still owns the area.
        self._activation_seq: int = 0

        # Activations still awaiting their light commands. A visual scene
        # commits its state only after them, so while this is non-zero the
        # committed scene may be about to change.
        self._activations_in_flight: int = 0

        # Scene self-healing: monotonic timestamps of recent re-asserts per
        # entity (loop-cap window), and the pending post-settle self-check.
        self._heal_attempts: dict[str, list[float]] = {}
        self._heal_selfcheck_handle: asyncio.TimerHandle | None = None

        # Pending re-drive after a light sync entity turns off. The area
        # counts as synced until it runs, so the bridge's restore of the
        # lights it streamed to is not read as a manual change.
        self._light_sync_end_handle: asyncio.TimerHandle | None = None

        # Seed the manual-detection grace clock so the first 10s after
        # controller construction (including post-restart) are protected
        # from spurious manual detection (D15).
        self._state.last_scene_change_monotonic = time.monotonic()

        # Until reconcile_startup_state() rebuilds the scene targets, a light
        # report has nothing to be compared with.
        self.reconciled = False

        # Deadlines to be restored by restore_timers() after HA startup (D4).
        self._pending_timer_restore: dict[str, str | None] = {}

        # Leader/follower wiring (populated by __init__.py after every
        # controller exists). Leaderless areas keep `leader = None`;
        # leaders without followers keep `followers == []`.
        self.leader: AreaLightingController | None = None
        self.followers: list[AreaLightingController] = []

        # Circadian adjuster: connected to the clock's tick and to its lights'
        # and sleep entities' state changes while the area is in circadian, or
        # in a visual scene with circadian lights.
        # Commanded-at times are monotonic, per light entity id. Stopping the
        # adjuster starts a new generation, and a tick left over from an
        # older one drops its work and does not hold off the new one's ticks.
        self._circadian_unsubs: list[Callable[[], None]] = []
        self._circadian_generation: int = 0
        self._circadian_tick_generation: int | None = None
        # Resolved when the newest tick finishes, so an alert's end can wait
        # for its route commands to land before the router re-reads the lights.
        self._circadian_tick_done: asyncio.Future[None] | None = None
        self._circadian_commanded_at: dict[str, float] = {}
        self._animation_unsub: Callable[[], None] | None = None
        self._animation_generation = 0
        self._animation_tick_generation: int | None = None
        self._animation_name: str | None = None
        self._animation_reload_pending = False
        # The last raise/lower step sent to each bulb. The next press steps
        # from its level while the bulb still reports a level the step
        # replaced.
        self._brightness_steps_sent: dict[str, _BrightnessStep] = {}
        self._brightness_step_lock = asyncio.Lock()
        self._brightness_step_unsub: Callable[[], None] | None = None
        self._brightness_step_listened_ids: list[str] = []

        self._kelvin_router = self._build_kelvin_router()

    def _build_kelvin_router(self) -> CircadianKelvinRouter | None:
        routes = self.area.circadian_kelvin_routes
        if routes is None:
            return None
        return CircadianKelvinRouter(self.hass, self.area.id, routes)

    def apply_config(self, area: AreaConfig, global_config: AreaLightingConfig) -> None:
        """Apply a reloaded config, keeping the state and the running timers.

        A timer is cancelled when the area has none of its sensors left, or
        when one of them is already on. Such a sensor sends no event when its
        listener is registered, and neither timer rechecks its sensors when it
        expires. No light is turned on for it. The caller rewires the leader
        links this clears and registers the new listeners before it next
        awaits, so no sensor change goes unheard. It then resumes circadian.
        An area in a scene the new config drops switches to manual.
        """
        old_scene = self._get_scene_config(self.current_scene)
        self._animation_reload_pending = self._animation_reload_pending or bool(
            old_scene and old_scene.animations
        )
        self._stop_animation()
        self._stop_circadian()
        self.area = area
        self._global_config = global_config
        self._scene_self_heal = global_config.scene_self_heal
        if not self._scene_self_heal and self._heal_selfcheck_handle is not None:
            self._heal_selfcheck_handle.cancel()
            self._heal_selfcheck_handle = None
        self._kelvin_router = self._build_kelvin_router()
        self.leader = None
        self.followers = []
        motion_ids = area.motion_light_motion_sensor_ids
        if not motion_ids or self._any_on(motion_ids):
            self._motion_timer.cancel()
            self._motion_night_timer.cancel()
        occupancy_ids = area.occupancy_light_sensor_ids
        if not occupancy_ids or self._any_on(occupancy_ids):
            self._occupancy_timer.cancel()
        self._leave_removed_scene()
        if self._state.is_scene:
            self._rebuild_scene_tracking()
        self._enforce_occupancy_timer()
        self._notify_state_change()

    def _any_on(self, entity_ids: list[str]) -> bool:
        return any(self._get_state(eid) == STATE_ON for eid in entity_ids)

    # ── Persistence ────────────────────────────────────────────────────

    def load_persisted_state(self, data: dict) -> None:
        """Restore state from a persistence dict."""
        if not data:
            return
        if "area_state" in data:
            self._state = AreaState.from_dict(data["area_state"])
            self._state_was_persisted = True
        if "motion_light_enabled" in data:
            self._motion_light_enabled = bool(data["motion_light_enabled"])
        if "ambience_enabled" in data:
            self._ambience_enabled = bool(data["ambience_enabled"])
        if "night_mode" in data:
            self._night_mode = bool(data["night_mode"])
        # Read the new key first; fall back to the legacy "override_ambient"
        # key so existing persisted state migrates cleanly.
        if "motion_override_ambient" in data:
            self._motion_override_ambient = bool(data["motion_override_ambient"])
        elif "override_ambient" in data:
            self._motion_override_ambient = bool(data["override_ambient"])
        if "occupancy_timeout_enabled" in data:
            self._occupancy_timeout_enabled = bool(data["occupancy_timeout_enabled"])
        # Fadeout: prefer new split keys; fall back to the legacy single
        # key (which was used for motion timer expiry, so migrate to the
        # motion_fadeout value).
        if "manual_fadeout_seconds" in data:
            self._manual_fadeout_seconds = float(data["manual_fadeout_seconds"])
        if "motion_fadeout_seconds" in data:
            self._motion_fadeout_seconds = float(data["motion_fadeout_seconds"])
        elif "fadeout_seconds" in data:
            self._motion_fadeout_seconds = float(data["fadeout_seconds"])
        # User-tunable timer durations (new in T18)
        if "motion_off_duration_seconds" in data:
            self._motion_off_duration_seconds = float(data["motion_off_duration_seconds"])
        if "motion_night_off_duration_seconds" in data:
            self._motion_night_off_duration_seconds = float(
                data["motion_night_off_duration_seconds"]
            )
        if "occupancy_off_duration_seconds" in data:
            self._occupancy_off_duration_seconds = float(data["occupancy_off_duration_seconds"])
        if "occupancy_night_off_duration_seconds" in data:
            self._occupancy_night_off_duration_seconds = float(
                data["occupancy_night_off_duration_seconds"]
            )
        if "timer_deadlines" in data:
            self._pending_timer_restore = data["timer_deadlines"] or {}
        # Re-seed the monotonic grace clock on every load (D15)
        self._state.last_scene_change_monotonic = time.monotonic()
        _LOGGER.debug("Area %s: restored state %s", self.area.id, data)

    def state_dict(self) -> dict:
        """Return current persistent state as a dict."""
        return {
            "area_state": self._state.to_dict(),
            "motion_light_enabled": self._motion_light_enabled,
            "ambience_enabled": self._ambience_enabled,
            "night_mode": self._night_mode,
            "motion_override_ambient": self._motion_override_ambient,
            "occupancy_timeout_enabled": self._occupancy_timeout_enabled,
            "manual_fadeout_seconds": self._manual_fadeout_seconds,
            "motion_fadeout_seconds": self._motion_fadeout_seconds,
            "motion_off_duration_seconds": self._motion_off_duration_seconds,
            "motion_night_off_duration_seconds": self._motion_night_off_duration_seconds,
            "occupancy_off_duration_seconds": self._occupancy_off_duration_seconds,
            "occupancy_night_off_duration_seconds": self._occupancy_night_off_duration_seconds,
            "timer_deadlines": {
                "motion_off": (
                    self._motion_timer.deadline_utc.isoformat()
                    if self._motion_timer.deadline_utc
                    else None
                ),
                "motion_night_off": (
                    self._motion_night_timer.deadline_utc.isoformat()
                    if self._motion_night_timer.deadline_utc
                    else None
                ),
                "occupancy_off": (
                    self._occupancy_timer.deadline_utc.isoformat()
                    if self._occupancy_timer.deadline_utc
                    else None
                ),
            },
        }

    async def restore_timers(self) -> None:
        """Re-arm or fire timers based on persisted deadlines (D4).

        Called once during _on_started after HA and its integrations
        are fully loaded. Past-due timers fire immediately through
        their normal callbacks (lighting_off_fade path).

        After restoring persisted timers, enforces the occupancy
        invariant so areas that are active on startup get a timer
        even if one wasn't running before shutdown.
        """
        if self._pending_timer_restore:
            mapping = {
                "motion_off": self._motion_timer,
                "motion_night_off": self._motion_night_timer,
                "occupancy_off": self._occupancy_timer,
            }
            for key, timer in mapping.items():
                iso = self._pending_timer_restore.get(key)
                if not iso:
                    continue
                deadline = dt_util.parse_datetime(iso)
                if deadline is None:
                    _LOGGER.warning(
                        "Area %s: could not parse timer deadline %r for %s",
                        self.area.id,
                        iso,
                        key,
                    )
                    continue
                timer.restore(deadline)
            self._pending_timer_restore = {}
        self._enforce_occupancy_timer()

    def reconcile_startup_state(self) -> None:
        """Reconcile persisted state with actual light state on startup.

        If persisted state is OFF but any physical light is on, transition
        to MANUAL so the tracked state matches reality.  Only runs when
        state was actually loaded from persistence (not on first-ever
        startup with default OFF).

        When the persisted state is a scene, the scene's target tracking
        is rebuilt (persistence stores only the slug): without it, the
        first post-grace light state report after a restart would have no
        target to match and falsely latch the area to manual. The rebuilt
        targets are stamped with command metadata exactly like a normal
        activation so the grace/settle logic behaves, and under demand
        response they carry the shed filter with the shed set recomputed
        so diagnostics are accurate immediately after restart. Circadian
        tracks no scene targets (manual detection skips circadian areas),
        so only its shed set is recomputed. A persisted scene the config no
        longer has switches the area to manual. No lights are driven here:
        physical state is preserved.
        """
        self.reconciled = True
        if not self._state_was_persisted:
            return
        if self._leave_removed_scene():
            self._enforce_occupancy_timer()
            self._notify_state_change()
        elif self._state.is_scene:
            self._rebuild_scene_tracking()
        elif self._state.is_circadian and self._demand_response_active():
            self._dr_shed_ids = self._compute_circadian_shed_ids()
        if not self._state.is_off:
            return
        for light in self.area.lights:
            state = self.hass.states.get(light.id)
            if state is not None and state.state == "on":
                _LOGGER.info(
                    "Area %s: persisted state is OFF but %s is on — transitioning to manual",
                    self.area.id,
                    light.id,
                )
                self._state.transition_to_manual()
                self._notify_state_change()
                return

    def _leave_removed_scene(self) -> bool:
        """Switch to manual if the area shows a scene its config no longer has.

        The lights stay as they are, and the circadian adjuster stops driving
        the scene's circadian lights. Tracking the missing slug would let a
        demand-response re-drive or self-heal apply it through the skeleton
        path. Bumping the activation sequence makes an in-flight re-drive of
        the slug yield instead of committing it. Returns whether it switched.
        """
        if not self._state.is_scene or self._state.scene_slug in self.area.scene_slugs:
            return False
        _LOGGER.info(
            "Area %s: scene %s is no longer configured, switching to manual",
            self.area.id,
            self._state.scene_slug,
        )
        self._activation_seq += 1
        self._active_scene_targets = {}
        self._dr_shed_ids = frozenset()
        self._stop_circadian()
        self._state.transition_to_manual()
        return True

    def _rebuild_scene_tracking(self) -> None:
        """Rebuild the active scene's targets and shed set from the config."""
        self._active_scene_targets = self._effective_scene_targets(self._state.scene_slug)
        self._dr_shed_ids = self._compute_scene_shed_ids(self._state.scene_slug)
        self._stamp_targets_with_command_metadata(None)

    @staticmethod
    def _timer_remaining_seconds(timer: TimerHandle) -> float | None:
        """Seconds until the timer fires, or None if inactive."""
        if not timer.is_active or timer.deadline_utc is None:
            return None
        now = dt_util.utcnow()
        remaining = (timer.deadline_utc - now).total_seconds()
        # Round to 1 decimal for readability
        return float(round(max(0.0, remaining), 1))

    def _motion_sensor_states(self) -> dict[str, dict[str, str | None]]:
        """Return current state and last_changed for all motion/occupancy sensors."""
        sensor_ids: list[str] = []
        if self.area.motion_light_motion_sensor_ids:
            sensor_ids.extend(self.area.motion_light_motion_sensor_ids)
        if self.area.occupancy_light_sensor_ids:
            sensor_ids.extend(self.area.occupancy_light_sensor_ids)
        result: dict[str, dict[str, str | None]] = {}
        for entity_id in sensor_ids:
            state_obj = self.hass.states.get(entity_id)
            if state_obj is not None:
                result[entity_id] = {
                    "state": state_obj.state,
                    "last_changed": state_obj.last_changed.isoformat(),
                }
            else:
                result[entity_id] = {"state": None, "last_changed": None}
        return result

    def diagnostic_snapshot(self) -> dict:
        """Return full state including transient flags for diagnostics."""
        return {
            "state": self._state.state.value,
            "scene_slug": self._state.scene_slug,
            "source": self._state.source.value,
            "ambient_like": self.is_ambient_like,
            "dimmed": self._state.dimmed,
            "previous_scene": self._state.previous_scene,
            "motion_light_enabled": self._motion_light_enabled,
            "ambience_enabled": self._ambience_enabled,
            "night_mode": self._night_mode,
            "motion_override_ambient": self._motion_override_ambient,
            "occupancy_timeout_enabled": self._occupancy_timeout_enabled,
            "alert_active": self._alert_active,
            "light_sync_active": self.light_sync_active,
            "circadian_running": self.circadian_running,
            "circadian_lights": sorted(self._circadian_scene_light_ids()),
            "animation": self._animation_diagnostic(),
            "demand_response_active": self._demand_response_active(),
            "demand_response_shed": sorted(self._dr_shed_ids),
            "scene_self_heal_enabled": self._scene_self_heal,
            "scene_heal_attempts": {k: len(v) for k, v in self._heal_attempts.items()},
            "manual_fadeout_seconds": self._manual_fadeout_seconds,
            "motion_fadeout_seconds": self._motion_fadeout_seconds,
            "motion_off_duration_seconds": self._motion_off_duration_seconds,
            "motion_night_off_duration_seconds": self._motion_night_off_duration_seconds,
            "occupancy_off_duration_seconds": self._occupancy_off_duration_seconds,
            "occupancy_night_off_duration_seconds": self._occupancy_night_off_duration_seconds,
            "last_motion_event": self._last_motion_event,
            "motion_timer_active": self._motion_timer.is_active,
            "motion_night_timer_active": self._motion_night_timer.is_active,
            "occupancy_timer_active": self._occupancy_timer.is_active,
            "motion_timer_remaining_seconds": self._timer_remaining_seconds(self._motion_timer),
            "motion_night_timer_remaining_seconds": self._timer_remaining_seconds(
                self._motion_night_timer
            ),
            "occupancy_timer_remaining_seconds": self._timer_remaining_seconds(
                self._occupancy_timer
            ),
            "motion_sensors": self._motion_sensor_states(),
        }

    def _schedule_save(self, state: dict | None = None) -> None:
        """Schedule a save of `state`, by default the current state."""
        if self._closed:
            return
        storage = self.hass.data.get(DOMAIN, {}).get("state_storage")
        if storage is None:
            return
        self.hass.async_create_task(
            storage.async_save_area_state(self.area.id, state or self.state_dict())
        )

    # ── Backwards-compat properties for entity platforms ───────────────

    @property
    def is_occupied(self) -> bool:
        """True when lights are on due to a human-triggered action.

        Uses active lighting state as a proxy for physical presence:
        someone pressed a button, triggered motion lighting, etc.
        Automated activations (ambient zone, holiday mode) are excluded.
        """
        return self._state.is_on and self._state.source not in (
            ActivationSource.AMBIENCE,
            ActivationSource.HOLIDAY,
        )

    @property
    def current_scene(self) -> str:
        """Best-effort current scene slug for the select entity."""
        if self._state.is_off:
            return "off"
        if self._state.is_manual:
            return "manual"
        return self._state.scene_slug

    @current_scene.setter
    def current_scene(self, value: str) -> None:
        """Allow the select entity to manually set the scene.

        State-only: no light is commanded. Entering circadian, or a scene
        with circadian lights, starts the adjuster, so the lights follow at
        the next tick.
        """
        self._manual_takeover()
        was_held = self._scene_holds_occupancy
        # The previous scene's targets and pending self-check no longer apply.
        if self._heal_selfcheck_handle is not None:
            self._heal_selfcheck_handle.cancel()
            self._heal_selfcheck_handle = None
        self._active_scene_targets = {}
        self._dr_shed_ids = frozenset()
        if value == "circadian":
            self._state.transition_to_circadian(ActivationSource.USER)
            self._dr_shed_ids = self._compute_circadian_shed_ids()
            self._start_circadian()
        else:
            self._stop_circadian()
            if value == "off":
                self._state.transition_to_off(ActivationSource.USER)
            elif value == "manual":
                self._state.transition_to_manual()
            else:
                self._state.transition_to_scene(value, ActivationSource.USER)
                # Unstamped: nothing was commanded, so a change from here on
                # is a person's, not a fade settling.
                self._active_scene_targets = self._effective_scene_targets(value)
                self._dr_shed_ids = self._compute_scene_shed_ids(value)
                self._start_animation()
                if self._circadian_scene_light_ids():
                    self._start_circadian()
        self._sync_occupancy_hold(was_held)
        self._notify_state_change()

    def current_on_scene_slug(self) -> str | None:
        """Return the concrete on-scene slug the area is showing, or None.

        Returns None when the area is off, in an ambient-like scene
        (see is_ambient_like), or in manual mode. Otherwise returns
        the active scene slug (e.g. "evening", "circadian").

        Consumed by follower areas to decide whether to mirror the leader.
        """
        if self._state.is_off:
            return None
        if self._state.is_manual:
            return None
        if self.is_ambient_like:
            return None
        return self._state.scene_slug

    @property
    def is_ambient_like(self) -> bool:
        """Whether the area shows a scene playing the ambient role: ambient,
        a holiday's ambient scene, a holiday with no ambient scene, or a
        moody scene ambience or a holiday change lit."""
        return self.area.is_ambient_like(self._state.scene_slug, self._state.source.value)

    @property
    def _scene_holds_occupancy(self) -> bool:
        """Whether the current scene sets occupancy_timeout: false."""
        scene = self._get_scene_config(self._state.scene_slug)
        return scene is not None and not scene.occupancy_timeout

    @property
    def _occupancy_timeout_applies(self) -> bool:
        """Whether the occupancy timer may run: the area is lit, not
        ambient-like, and not in a scene with occupancy_timeout: false."""
        return not (self._state.is_off or self.is_ambient_like or self._scene_holds_occupancy)

    def _sync_occupancy_hold(self, was_held: bool) -> None:
        """Stop the occupancy timer on entering a scene with
        occupancy_timeout: false, and apply the usual rules on leaving one.

        For scene.turn_on and the select, which otherwise leave the timer
        as it was.
        """
        if self._scene_holds_occupancy:
            self._occupancy_timer.cancel()
        elif was_held:
            self._enforce_occupancy_timer()

    def _resolve_leader_on_slug(self) -> str | None:
        """Return the scene slug the follower should mirror, or None.

        Returns None when:
        - this controller has no leader
        - the leader is off, ambient, or manual
        - the leader's scene slug is not defined on this follower

        The caller (lighting_on) interprets None as "no hint — fall back to
        the area's own default on-scene logic".
        """
        if self.leader is None:
            return None
        leader_slug = self.leader.current_on_scene_slug()
        if leader_slug is None:
            return None
        if leader_slug not in self.area.scene_slugs:
            return None
        return leader_slug

    @property
    def dimmed(self) -> bool:
        return self._state.dimmed

    @property
    def circadian_active(self) -> bool:
        return self._state.is_circadian

    @property
    def circadian_running(self) -> bool:
        """Whether the circadian adjuster is connected to the clock's tick."""
        return bool(self._circadian_unsubs)

    @property
    def scene_self_heal_enabled(self) -> bool:
        return self._scene_self_heal

    @property
    def motion_light_enabled(self) -> bool:
        return self._motion_light_enabled

    @motion_light_enabled.setter
    def motion_light_enabled(self, value: bool) -> None:
        self._motion_light_enabled = value
        self._notify_state_change()

    @property
    def ambience_enabled(self) -> bool:
        return self._ambience_enabled

    @ambience_enabled.setter
    def ambience_enabled(self, value: bool) -> None:
        self._ambience_enabled = value
        self._notify_state_change()

    async def async_set_ambience_enabled(self, value: bool) -> None:
        """Set ambience_enabled and immediately apply ambient/off transition."""
        was_enabled = self._ambience_enabled
        self._ambience_enabled = value
        self._notify_state_change()
        if value == was_enabled:
            return
        if value:
            if self._is_ambient_zone_enabled():
                await self.handle_ambient_enabled()
        else:
            await self.handle_ambient_disabled()

    async def async_set_occupancy_timeout_enabled(self, enabled: bool) -> None:
        """Set occupancy_timeout_enabled and apply timer side effects.

        On→Off: cancels any running occupancy timer without firing the
        lights-off callback. Off→On: re-arms the timer if the area is
        currently in an on-scene with all occupancy sensors clear
        (via _enforce_occupancy_timer, which encodes those preconditions).
        Idempotent.
        """
        if self._occupancy_timeout_enabled == enabled:
            return
        self._occupancy_timeout_enabled = enabled
        if enabled:
            self._enforce_occupancy_timer()
        else:
            self._occupancy_timer.cancel()
        self._notify_state_change()  # also schedules the persistence save

    @property
    def night_mode(self) -> bool:
        return self._night_mode

    @night_mode.setter
    def night_mode(self, value: bool) -> None:
        self._night_mode = value
        self._notify_state_change()

    @property
    def motion_override_ambient(self) -> bool:
        return self._motion_override_ambient

    @motion_override_ambient.setter
    def motion_override_ambient(self, value: bool) -> None:
        self._motion_override_ambient = value
        self._notify_state_change()

    @property
    def occupancy_timeout_enabled(self) -> bool:
        return self._occupancy_timeout_enabled

    @property
    def manual_fadeout_seconds(self) -> float:
        return self._manual_fadeout_seconds

    @manual_fadeout_seconds.setter
    def manual_fadeout_seconds(self, value: float) -> None:
        self._manual_fadeout_seconds = float(value)
        self._notify_state_change()

    @property
    def motion_fadeout_seconds(self) -> float:
        return self._motion_fadeout_seconds

    @motion_fadeout_seconds.setter
    def motion_fadeout_seconds(self, value: float) -> None:
        self._motion_fadeout_seconds = float(value)
        self._notify_state_change()

    @property
    def motion_off_duration_seconds(self) -> float:
        return self._motion_off_duration_seconds

    @motion_off_duration_seconds.setter
    def motion_off_duration_seconds(self, value: float) -> None:
        self._motion_off_duration_seconds = float(value)
        self._notify_state_change()

    @property
    def motion_night_off_duration_seconds(self) -> float:
        return self._motion_night_off_duration_seconds

    @motion_night_off_duration_seconds.setter
    def motion_night_off_duration_seconds(self, value: float) -> None:
        self._motion_night_off_duration_seconds = float(value)
        self._notify_state_change()

    @property
    def occupancy_off_duration_seconds(self) -> float:
        return self._occupancy_off_duration_seconds

    @occupancy_off_duration_seconds.setter
    def occupancy_off_duration_seconds(self, value: float) -> None:
        self._occupancy_off_duration_seconds = float(value)
        self._notify_state_change()

    @property
    def occupancy_night_off_duration_seconds(self) -> float:
        return self._occupancy_night_off_duration_seconds

    @occupancy_night_off_duration_seconds.setter
    def occupancy_night_off_duration_seconds(self, value: float) -> None:
        self._occupancy_night_off_duration_seconds = float(value)
        self._notify_state_change()

    def add_state_listener(self, callback) -> None:
        self._state_listeners.append(callback)

    def remove_state_listener(self, callback) -> None:
        # Bound methods are equal, not identical, across attribute accesses.
        self._state_listeners = [c for c in self._state_listeners if c != callback]

    def _notify_state_change(self) -> None:
        if self._animation_name is not None and self._running_animation() is None:
            self._stop_animation()
        if (
            self.circadian_running
            and not self._state.is_circadian
            and not self._circadian_scene_light_ids()
        ):
            self._stop_circadian()
        self._log_state_snapshot_if_changed()
        for listener in self._state_listeners:
            listener()
        self._schedule_save()

    async def _sync_kelvin_router(self) -> None:
        """Tell the kelvin router about the current scene. No-op if absent."""
        if self._closed or self._kelvin_router is None:
            return
        await self._kelvin_router.sync_to_state(self._state.scene_slug)

    def _log_state_snapshot_if_changed(self) -> None:
        """Log a single line when primary state/scene/source changes.

        Avoids log spam from setters that don't change lighting state
        (e.g., ambience_enabled toggled to the same value).
        """
        snapshot = (
            self._state.state.value,
            self._state.scene_slug,
            self._state.source.value,
            self._state.dimmed,
        )
        if snapshot == getattr(self, "_last_logged_snapshot", None):
            return
        self._last_logged_snapshot = snapshot
        _LOGGER.debug(
            "Area %s: state state=%s scene=%s source=%s dimmed=%s",
            self.area.id,
            *snapshot,
        )

    # ── HA state helpers ───────────────────────────────────────────────

    def _get_state(self, entity_id: str) -> str:
        state = self.hass.states.get(entity_id)
        return state.state if state else "unknown"

    def _get_holiday_mode(self) -> str:
        return self._area_holiday(self._get_state(HOLIDAY_MODE_ENTITY))

    def _area_holiday(self, mode: str) -> str:
        """The holiday as this area sees it: one it has no scene for is none."""
        return mode if mode in self.area.scene_slugs else HOLIDAY_MODE_NONE

    def _is_ambient_zone_enabled(self) -> bool:
        if not self.area.ambient_lighting_zone:
            return False
        entity = f"{AMBIENT_ZONE_ENTITY_PREFIX}{self.area.ambient_lighting_zone}{AMBIENT_ZONE_ENTITY_SUFFIX}"
        return self._get_state(entity) == "on"

    def _get_ambient_scene_mode(self) -> str:
        return self._get_state(AMBIENT_SCENE_ENTITY)

    def _moody_target(self, mode: str | None = None) -> str | None:
        """Where ambience goes while input_select.ambient_scene, or *mode*,
        is moody.

        The area's moody scene for the holiday, or off_internal when it has
        none. None when the mode is not moody or no holiday is on, so the
        usual ambient rules apply. Reads the holiday from the select itself:
        an area without the holiday's scene still stays off rather than
        falling back to ambient.
        """
        if (mode or self._get_ambient_scene_mode()) != AMBIENT_SCENE_MODE_MOODY:
            return None
        holiday = self._get_state(HOLIDAY_MODE_ENTITY)
        if holiday not in HOLIDAY_SCENES:
            return None
        return self.area.holiday_moody_slug(holiday) or SCENE_OFF_INTERNAL

    def _ambience_target(self, mode: str | None = None) -> str | None:
        """The scene ambience lights in this area now, or under ambient
        scene *mode*, or None for none."""
        mode = mode or self._get_ambient_scene_mode()
        moody = self._moody_target(mode)
        if moody is not None:
            return None if moody == SCENE_OFF_INTERNAL else moody
        holiday = self._get_holiday_mode()
        if mode == AMBIENT_SCENE_MODE_HOLIDAY and holiday != HOLIDAY_MODE_NONE:
            return self.area.holiday_ambient_slug(holiday)
        if self.area.has_ambient_scene:
            return "ambient"
        return None

    def _is_daylight_enabled(self) -> bool:
        return self._get_state(CIRCADIAN_DAYLIGHT_ENABLED_ENTITY) == "on"

    # ── Service call helpers ───────────────────────────────────────────

    async def _call_service(self, service: str, **kwargs: Any) -> None:
        # Drop a command that starts after a reload or teardown closed this controller.
        if self._closed:
            return
        domain, svc = service.split(".", 1)
        _LOGGER.debug(
            "Area %s: service_call %s %s",
            self.area.id,
            service,
            self._fmt_service_kwargs(service, kwargs),
        )
        await self.hass.services.async_call(domain, svc, kwargs, blocking=True)

    @staticmethod
    def _fmt_service_kwargs(service: str, kwargs: dict[str, Any]) -> str:
        """Format service kwargs for logging — only the keys that matter.

        Keeps log lines grep-friendly by dropping noise. The selected keys
        are the ones a troubleshooter actually wants to see at a glance.
        """
        relevant_keys = (
            "entity_id",
            "brightness",
            "brightness_step_pct",
            "color_temp_kelvin",
            "rgb_color",
            "hs_color",
            "rgbw_color",
            "rgbww_color",
            "xy_color",
            "effect",
            "transition",
        )
        parts = [f"{k}={kwargs[k]}" for k in relevant_keys if k in kwargs]
        return " ".join(parts) if parts else "(no args)"

    def _propagate_to_followers(
        self,
        new_slug: str | None,
        reason,
    ) -> None:
        """Notify every follower of this leader's state transition.

        Schedules each follower's handle_leader_change as a separate HA
        task so they run asynchronously and independently. The follower
        applies its own Scenario B rules.

        `reason` is a LeaderReason — imported locally inside _activate_scene
        and handle_manual_light_change callers to avoid top-level clutter.
        """
        if not self.followers:
            return
        for follower in self.followers:
            self.hass.async_create_task(follower.handle_leader_change(self, new_slug, reason))

    def _stamp_targets_with_command_metadata(self, transition: float | None) -> None:
        """Record commanded_at and transition on every active scene target.

        Manual detection reads these to distinguish a real divergence
        from a bulb that's still settling into a commanded fade. The
        entries are replaced (not mutated) so the originating scene
        config dicts handed back by _resolve_raw_scene_targets stay clean.
        """
        now = time.monotonic()
        tx = float(transition) if transition is not None else 0.0
        for entity_id, target in list(self._active_scene_targets.items()):
            self._active_scene_targets[entity_id] = {
                **target,
                "commanded_at": now,
                "transition": tx,
            }
            self._active_scene_targets[entity_id].pop("animation_tick", None)

    async def _activate_scene(
        self,
        scene_slug: str,
        source: ActivationSource = ActivationSource.USER,
        transition: float | None = None,
        *,
        propagate_to_followers: bool = True,
        yield_if_superseded: bool = False,
    ) -> None:
        """Activate a scene, counting it in ``_activations_in_flight``."""
        self._activations_in_flight += 1
        try:
            await self._run_activation(
                scene_slug,
                source,
                transition,
                propagate_to_followers=propagate_to_followers,
                yield_if_superseded=yield_if_superseded,
            )
        finally:
            self._activations_in_flight -= 1

    async def _run_activation(
        self,
        scene_slug: str,
        source: ActivationSource,
        transition: float | None,
        *,
        propagate_to_followers: bool,
        yield_if_superseded: bool,
    ) -> None:
        """Activate a scene by slug, transitioning state with the given source.

        Behavioral scenes (off_internal, circadian) are handled directly.
        Any transition OUT of a circadian state stops the circadian
        adjuster first so it doesn't fight the new scene's light settings.

        Demand response needs no coordination here: the shed filter is
        folded into target resolution (_effective_scene_targets /
        _apply_scene_data), and a flag flip re-drives the area through
        this same path (reactivate_for_demand_response). Activations never
        wait on any demand-response state.

        `propagate_to_followers=False` suppresses follower propagation on
        top of the usual LEADER-source recursion guard. It is used by the
        demand-response re-drive, which re-activates every controller
        independently: propagating there would overwrite a follower's own
        scene with the leader's slug.
        """
        from .area_state import LeaderReason

        # Claim this activation. There is deliberately no lock (activations
        # must never wait on demand-response state), so a slow activation can
        # still be in flight when a newer one starts. The visual-scene path
        # below writes its targets before awaiting and its state after, so a
        # late resumer can leave the state describing its own scene while the
        # targets describe the newer one.
        #
        # Every activation claims, but only `yield_if_superseded` callers act
        # on losing the claim. Activations legitimately cascade (a scene apply
        # can drive handlers that activate another scene), and a cascade is not
        # a supersession: making every caller yield made outer activations drop
        # state their own descendants had triggered, which broke holiday and
        # ambient transitions. Only the demand-response re-drive, which is a
        # background replay with no user behind it, yields to a newer claim.
        self._activation_seq += 1
        my_activation = self._activation_seq
        self._animation_reload_pending = False
        self._stop_animation()

        if scene_slug == SCENE_OFF_INTERNAL:
            self._stop_circadian()
            if transition is None:
                transition = self._manual_fade_seconds()
            await self._turn_off_all_lights(transition)
            if self._closed:
                return
            if my_activation != self._activation_seq:
                # A newer activation claimed the area while the lights were
                # turning off. Its light commands went out after these, so it
                # owns the area. Unlike a visual scene, nothing an off awaits
                # starts an activation of its own, so every caller yields.
                return
            self._active_scene_targets = {}
            self._dr_shed_ids = frozenset()
            self._state.transition_to_off(source)
            self._enforce_occupancy_timer()
            self._notify_state_change()
            await self._sync_kelvin_router()
            if propagate_to_followers and source != ActivationSource.LEADER:
                self._propagate_to_followers(None, LeaderReason.OFF)
            return

        if scene_slug == SCENE_CIRCADIAN:
            self._active_scene_targets = {}
            await self._activate_circadian(source)
            if propagate_to_followers and source != ActivationSource.LEADER:
                self._propagate_to_followers(
                    SCENE_CIRCADIAN,
                    LeaderReason.SCENE_ACTIVATED,
                )
            return

        # Visual scene → stop the circadian adjuster first so its ticks stop
        # overriding the scene's color/brightness, then apply + transition.
        # A scene with circadian lights starts it again once committed.
        self._stop_circadian()
        animation = self._selected_animation(scene_slug)
        applied_step = (
            step_number(dt_util.utcnow().timestamp(), animation[1].period)
            if animation is not None
            else None
        )
        if transition is None:
            transition = DEFAULT_ON_TRANSITION_SECONDS
        self._active_scene_targets = self._effective_scene_targets(scene_slug)
        self._dr_shed_ids = self._compute_scene_shed_ids(scene_slug)
        self._stamp_targets_with_command_metadata(transition)
        self._stamp_circadian_targets()
        try:
            await self._apply_scene_data(scene_slug, transition)
            if self._closed:
                return
            if yield_if_superseded and my_activation != self._activation_seq:
                # A newer activation claimed the area while this one was applying.
                # It has already written the targets and will write the state, so
                # committing here would leave the two describing different scenes.
                # Its light commands were issued after ours, so they win visually
                # too; there is nothing left for this activation to do.
                _LOGGER.debug(
                    "Area %s: activation of %s superseded, skipping state commit",
                    self.area.id,
                    scene_slug,
                )
                return
            self._schedule_post_settle_selfcheck(transition)
            self._clear_scene_drift_issue()
            self._state.transition_to_scene(scene_slug, source)
        finally:
            if my_activation == self._activation_seq and self.current_scene == scene_slug:
                self._start_animation(applied_step)
                if self._circadian_scene_light_ids():
                    self._start_circadian()
        self._enforce_occupancy_timer()
        self._notify_state_change()
        await self._sync_kelvin_router()

        if propagate_to_followers and source != ActivationSource.LEADER:
            if self.area.is_ambient_like(scene_slug, source.value):
                self._propagate_to_followers(scene_slug, LeaderReason.AMBIENT)
            else:
                self._propagate_to_followers(
                    scene_slug,
                    LeaderReason.SCENE_ACTIVATED,
                )

    def circadian_kelvin(self) -> float | None:
        """The clock's current kelvin, which the kelvin routes follow. None
        when the clock has no values. The controller and the router both
        read it here, so both select the same route."""
        values = self._circadian_values()
        return values.kelvin if values is not None else None

    def _active_route_index(self, routes: CircadianKelvinRoutesConfig) -> int:
        """The router's active route, or before its first reconcile the route
        it will select."""
        current_idx = self._kelvin_router.current_index if self._kelvin_router is not None else None
        if current_idx is not None:
            return current_idx
        return select_route(routes.routes, self.circadian_kelvin(), None)

    def _circadian_on_ids(self) -> list[str]:
        """Individual lights (config order) that circadian activation turns on.

        With kelvin routes only the ACTIVE route is lit at any colortemp, so
        the route portion of the on-set is the active route's lights only
        (sizing it over every route would over-count and keep inactive-route
        lights at the expense of active ones), plus grouped lights outside
        any route. Without routes: all grouped lights.

        The router is the authority on the active route: once it has
        published an index (its reconcile publishes BEFORE it has this
        controller refresh the shed set), that index is used directly, which
        also carries the router's hysteresis grace. Only before the router's
        first reconcile (a fresh circadian activation) is the route selected
        here, from the same kelvin and with no prior index, so
        the router's follow-up reconcile lands on the same route. A route's
        cluster entities are expanded to their members (the shed universe is
        individual lights).
        """
        routes = self.area.circadian_kelvin_routes
        if routes is None:
            return [light.id for light in self.area.lights if light.circadian_group]
        active = self._expand_cluster_ids(routes.routes[self._active_route_index(routes)].lights)
        route_lights = self._expand_cluster_ids(routes.all_route_lights)
        return [
            light.id
            for light in self.area.lights
            if light.id in active or (light.circadian_group and light.id not in route_lights)
        ]

    def _compute_circadian_shed_ids(self) -> frozenset[str]:
        if not self._demand_response_active():
            return frozenset()
        ordered = [light.id for light in self.area.lights]
        return frozenset(demand_response_shed_ids(ordered, self._circadian_on_ids()))

    async def _activate_circadian(
        self,
        source: ActivationSource = ActivationSource.USER,
    ) -> None:
        """Activate circadian mode.

        Applies the demand-response shed filter at activation time
        (_compute_circadian_shed_ids); a flag flip re-runs this same
        method via reactivate_for_demand_response. The kelvin-router sync
        at the end acquires only the router's _reconcile_lock, and
        recompute_and_apply_circadian_dr, which the router calls back,
        takes no lock at all.
        """
        self._state.transition_to_circadian(source)
        self._dr_shed_ids = self._compute_circadian_shed_ids()
        self._enforce_occupancy_timer()
        self._notify_state_change()

        self._start_circadian()
        generation = self._circadian_generation

        values = self._circadian_values()
        tasks: list = []
        for light in self.area.all_lights:
            if (
                self.area.circadian_kelvin_routes is not None
                and light.id in self.area.circadian_kelvin_routes.all_route_lights
            ):
                continue
            if self._demand_response_active() and light.is_cluster:
                # Never drive a cluster entity under DR: a zone turn_on would
                # relight shed members through the aggregate. Its members are
                # driven individually; clusters are not in the shed universe,
                # so no turn_off either.
                continue
            if light.id in self._dr_shed_ids:
                # Shed for demand response: force off (route-light shedding is
                # handled by the kelvin router, which reads dr_shed_ids).
                tasks.append(
                    self.async_circadian_call(generation, "light.turn_off", entity_id=light.id)
                )
                continue
            payload = self._circadian_payload(light, values) if values is not None else None
            if payload is None:
                continue
            tasks.append(
                self._send_circadian(payload, CIRCADIAN_INITIAL_TRANSITION_SECONDS, generation)
            )
        if tasks:
            await asyncio.gather(*tasks)
        await self._sync_kelvin_router()

    def _circadian_values(self) -> CircadianValues | None:
        clock = self.hass.data.get(DOMAIN, {}).get("circadian_clock")
        return clock.values() if clock is not None else None

    def _circadian_payload(
        self,
        light: LightConfig,
        values: CircadianValues,
        scene_target: Mapping[str, Any] | None = None,
    ) -> dict[str, Any] | None:
        """light.turn_on data for one grouped light, or None when the light
        has no group or no circadian_type.

        A visual scene's circadian stanza, passed as `scene_target`, may set
        min_brightness and max_brightness in place of the group's. The
        group's sleep override still wins.
        """
        group = self.area.circadian_group_for_light(light)
        if group is None or light.circadian_type is None:
            return None
        sleep_state = self.hass.states.get(group.sleep_entity) if group.sleep_entity else None
        if sleep_state is not None and sleep_state.state in group.sleep_state:
            kelvin: float = group.sleep_colortemp
            brightness_pct: float = group.sleep_brightness
        else:
            kelvin = values.kelvin
            toggles = self.hass.data.get(DOMAIN, {}).get("global")
            reduction = toggles.circadian_min_brightness_reduction if toggles else 0.0
            bounds = scene_target or {}
            brightness_pct = circadian.brightness_pct(
                values.percent,
                circadian.reduced_min_brightness(
                    bounds.get("min_brightness", group.min_brightness), reduction
                ),
                bounds.get("max_brightness", group.max_brightness),
            )
        return {
            "entity_id": light.id,
            **circadian.turn_on_payload(light.circadian_type, kelvin, brightness_pct),
        }

    async def recompute_and_apply_circadian_dr(self) -> None:
        """Refresh the circadian demand-response shed set for the CURRENT
        kelvin route and re-drive ONLY the non-route circadian lights whose
        shed status FLIPPED between the old and new set. Flip-only makes a
        reconcile with an unchanged shed set a strict no-op: it never
        relights an unchanged kept light that happens to be off, and never
        re-offs an unchanged shed light.

        Called by the kelvin router at the top of its reconcile (before it
        reads dr_shed_ids), so it must never call back into the router;
        route lights are the router's to drive.

        Outside circadian the shed set belongs to the visual scene, which
        computed it at activation, so it is left alone.
        """
        if not self._state.is_circadian:
            return
        if not self._demand_response_active():
            self._dr_shed_ids = frozenset()
            return
        generation = self._circadian_generation
        old_shed = self._dr_shed_ids
        new_shed = self._compute_circadian_shed_ids()
        self._dr_shed_ids = new_shed
        if old_shed == new_shed:
            return

        flipped = old_shed ^ new_shed
        routes = self.area.circadian_kelvin_routes
        # Cluster route entities expand to members: a flipped member of a
        # routed zone is the router's to drive, not this flip loop's.
        route_lights = self._expand_cluster_ids(routes.all_route_lights) if routes else set()
        values = self._circadian_values()
        tasks: list = []
        for light in self.area.lights:
            if light.id not in flipped or light.id in route_lights:
                continue
            state = self.hass.states.get(light.id)
            is_on = state is not None and state.state == STATE_ON
            if light.id in new_shed:
                if is_on:
                    tasks.append(
                        self.async_circadian_call(generation, "light.turn_off", entity_id=light.id)
                    )
            elif not is_on and values is not None:
                payload = self._circadian_payload(light, values)
                if payload is not None:
                    tasks.append(
                        self._send_circadian(
                            payload, CIRCADIAN_INITIAL_TRANSITION_SECONDS, generation
                        )
                    )
        if tasks:
            await asyncio.gather(*tasks)

    async def _apply_scene_data(
        self,
        scene_slug: str,
        transition: float | None = None,
    ) -> None:
        """Apply light states for a visual scene from snapshot or config.

        When the area has Hue Zone-style light clusters with members,
        the dispatcher coalesces per-light commands into per-cluster
        commands wherever a cluster's members all share the same target
        state. This reduces per-scene command latency and avoids
        sequential-per-light flicker.
        """
        from .cluster_dispatch import select_dispatch_commands

        scene_cfg = self._get_scene_config(scene_slug)
        entities = self._scene_entities(scene_slug)
        if transition is None:
            transition = DEFAULT_ON_TRANSITION_SECONDS

        if entities:
            light_entities = self._effective_scene_targets(scene_slug)
            animation = self._selected_animation(scene_slug)
            cluster_specs = [
                (light.id, list(light.members))
                for light in self.area.light_clusters
                if light.is_cluster and animation is None
            ]
            commands = select_dispatch_commands(light_entities, cluster_specs)
            results = await asyncio.gather(
                *[
                    self._apply_light_state(entity_id, state_data, transition)
                    for entity_id, state_data in commands
                ],
                return_exceptions=animation is not None,
            )
            for (entity_id, _), result in zip(commands, results, strict=True):
                if isinstance(result, Exception):
                    _LOGGER.warning(
                        "Area %s: animation update of %s failed: %s",
                        self.area.id,
                        entity_id,
                        result,
                    )
        else:
            # No snapshot -> role-based on/off. Lights in the scene's
            # group_exclude are skipped entirely (matching
            # scene.py._apply_skeleton) so the two apply paths issue the same
            # commands. Under DR, shed the on-set tail (sized over the
            # exclude-filtered on-set) and skip cluster entities (a cluster
            # command would turn on shed members through the zone).
            excluded = set(scene_cfg.group_exclude) if scene_cfg else set()
            dr = self._demand_response_active()
            shed: set[str] = set()
            if dr:
                ordered = [light.id for light in self.area.lights]
                on_ids = [
                    light.id
                    for light in self.area.lights
                    if light.in_scene(scene_slug) and light.id not in excluded
                ]
                shed = set(demand_response_shed_ids(ordered, on_ids))
            tasks = []
            for light in self.area.all_lights:
                if light.id in excluded:
                    continue
                if dr and light.is_cluster:
                    continue
                svc_data: dict[str, Any] = {"entity_id": light.id}
                if transition is not None:
                    svc_data["transition"] = transition
                if light.in_scene(scene_slug) and light.id not in shed:
                    tasks.append(self._call_service("light.turn_on", **svc_data))
                else:
                    tasks.append(self._call_service("light.turn_off", **svc_data))
            if tasks:
                await asyncio.gather(*tasks)

    async def _apply_light_state(
        self,
        entity_id: str,
        state_data: dict,
        transition: float | None = None,
    ) -> None:
        target_state = state_data.get("state", "off")
        svc_data: dict[str, Any] = {"entity_id": entity_id}
        if transition is not None:
            svc_data["transition"] = transition

        if target_state == "on":
            svc_data.update(light_turn_on_data(state_data))
            await self._call_service("light.turn_on", **svc_data)
        else:
            await self._call_service("light.turn_off", **svc_data)

    def _get_scene_config(self, scene_slug: str) -> SceneConfig | None:
        for s in self.area.scenes:
            if s.slug == scene_slug:
                return s
        return None

    def _scene_entities(self, scene_slug: str) -> dict[str, dict]:
        """Read snapshot or configured entities, retaining animation exclusions.

        Configured circadian stanzas replace or join a snapshot's entries, so
        a snapshot never freezes a light that follows the curve.
        """
        storage = self.hass.data.get(DOMAIN, {}).get("scene_storage")
        stored = storage.get_scene_data(self.area.id, scene_slug) if storage else None
        scene_cfg = self._get_scene_config(scene_slug)
        configured = scene_cfg.entities if scene_cfg and scene_cfg.entities else {}
        entities = dict(stored or configured)
        circadian = {
            eid: dict(state) for eid, state in configured.items() if state.get("circadian")
        }
        # A stored cluster target would drive its circadian members too, so
        # hand it to the cluster's other members instead.
        for cluster in self.area.light_clusters:
            if cluster.id in entities and circadian.keys() & set(cluster.members):
                state = entities.pop(cluster.id)
                for member in cluster.members:
                    entities.setdefault(member, state)
        merged = {
            eid: {
                **state,
                **({"animate": False} if configured.get(eid, {}).get("animate") is False else {}),
            }
            for eid, state in entities.items()
        }
        merged.update(circadian)
        return merged

    def _resolve_raw_scene_targets(self, scene_slug: str) -> dict[str, dict]:
        """Resolve the per-light target states for a scene.

        Uses the same priority as _apply_scene_data: stored snapshot →
        inline config entities → role-based skeleton. Returns a dict
        mapping entity_id → target state dict. In the skeleton fallback,
        lights in the active scene's group_exclude are intentionally
        OMITTED (left untracked and untouched). A circadian stanza resolves
        to an on target carrying what the circadian scene would send now.
        """
        scene_cfg = self._get_scene_config(scene_slug)
        entities = self._scene_entities(scene_slug)
        if entities:
            entities = {eid: state for eid, state in entities.items() if eid.startswith("light.")}
            animation = self._selected_animation(scene_slug)
            if animation is not None:
                config = animation[1]
                clusters = self._cluster_entity_ids()
                targets = build_step_targets(
                    {eid: target for eid, target in entities.items() if eid not in clusters},
                    config,
                    step_number(dt_util.utcnow().timestamp(), config.period),
                    clusters,
                )
            else:
                targets = {
                    eid: {key: value for key, value in state.items() if key != "animate"}
                    for eid, state in entities.items()
                }
            self._resolve_circadian_targets(targets)
            return targets

        # Skeleton fallback: role-based on/off, no attribute targets. Lights
        # in the scene's group_exclude are OMITTED entirely (matching
        # scene.py._apply_skeleton, which never commands them): group_exclude
        # means left untouched, so an off-target here would let a demand-
        # response re-activation or self-heal turn off a light the scene
        # must not manage.
        # Their absence also keeps them out of the on-set used to size the
        # DR shed, so shed sizing agrees with the scene entity's apply path.
        excluded = set(scene_cfg.group_exclude) if scene_cfg else set()
        return {
            light.id: {"state": "on" if light.in_scene(scene_slug) else "off"}
            for light in self.area.all_lights
            if light.id not in excluded
        }

    def _resolve_circadian_targets(self, targets: dict[str, dict]) -> None:
        """Add the circadian scene's current payload to each circadian target.

        The targets are fresh copies, so they are updated in place. Before the
        clock has values a target stays a bare on target. The circadian key
        stays, and light_turn_on_data never sends it.
        """
        values = self._circadian_values()
        if values is None:
            return
        lights = {light.id: light for light in self.area.lights}
        for entity_id, target in targets.items():
            if not target.get("circadian"):
                continue
            payload = self._circadian_payload(lights[entity_id], values, target)
            if payload is not None:
                del payload["entity_id"]
                target.update(payload)

    def is_group_excluded(self, entity_id: str) -> bool:
        """Whether the active scene's group_exclude covers this light.

        Excluded lights are absent from _active_scene_targets (the scene
        must leave them untouched), so manual detection consults this to
        avoid treating their state changes as overrides of a scene that
        never managed them.
        """
        if not self._state.is_scene:
            return False
        scene_cfg = self._get_scene_config(self._state.scene_slug)
        return scene_cfg is not None and entity_id in scene_cfg.group_exclude

    def _demand_response_active(self) -> bool:
        toggles = self.hass.data.get(DOMAIN, {}).get("global")
        return toggles is not None and toggles.demand_response_active

    def _cluster_entity_ids(self) -> set[str]:
        """Entity ids of the area's Hue-Zone-style light clusters."""
        return {cluster.id for cluster in self.area.light_clusters}

    def _expand_cluster_ids(self, entity_ids: Iterable[str]) -> set[str]:
        """Replace cluster entity ids with their member ids (others pass
        through). Used wherever the shed universe (individual lights) must
        line up with a set that may contain cluster entities, e.g. a kelvin
        route whose `lights` entry is a Hue Zone."""
        members_by_cluster = {c.id: c.members for c in self.area.light_clusters}
        out: set[str] = set()
        for entity_id in entity_ids:
            members = members_by_cluster.get(entity_id)
            out.update(members if members else (entity_id,))
        return out

    @property
    def dr_shed_ids(self) -> frozenset[str]:
        """Individual lights the current activation shed for demand response."""
        return self._dr_shed_ids

    @property
    def demand_response_active(self) -> bool:
        """Whether the global demand-response flag is active."""
        return self._demand_response_active()

    def _effective_scene_targets(self, scene_slug: str) -> dict[str, dict]:
        """Raw scene targets, with the demand-response shed filter applied
        when the global DR flag is active. Shed bulbs carry an off-target so
        manual detection and self-heal treat them as intended-off. Cluster
        entities are dropped under DR: a snapshot's zone entry would survive
        as an `on` target (only individual lights are shed) and self-heal
        would relight shed members through the zone."""
        targets = self._resolve_raw_scene_targets(scene_slug)
        if self._demand_response_active():
            # Clusters out first: see _apply_scene_data for why they must not
            # reach the shed computation.
            clusters = self._cluster_entity_ids()
            targets = {eid: st for eid, st in targets.items() if eid not in clusters}
            targets = apply_demand_response(targets, [light.id for light in self.area.lights])
        return targets

    def _compute_scene_shed_ids(self, scene_slug: str) -> frozenset[str]:
        if not self._demand_response_active():
            return frozenset()
        ordered = [light.id for light in self.area.lights]
        raw = self._resolve_raw_scene_targets(scene_slug)
        # Mirror _effective_scene_targets exactly: clusters excluded, and the
        # on-set taken from the raw targets rather than the config list, so
        # undeclared bulbs are tracked as shed too. If this set disagreed with
        # what was actually shed, self-heal would relight the difference.
        clusters = self._cluster_entity_ids()
        on_ids = [
            eid
            for eid, state in raw.items()
            if eid not in clusters and isinstance(state, dict) and state.get("state") == "on"
        ]
        return frozenset(demand_response_shed_ids(ordered, on_ids))

    async def reactivate_for_demand_response(self) -> None:
        """Re-drive this area through its normal activation path so the
        (now-flipped) demand-response filter is applied.

        Called for every controller by the global demand-response setter,
        and by execute_alert when an alert overlapped a flip. No lock:
        this is an ordinary activation, so it can never block or be
        blocked by normal light control. Manual, off and dimmed areas are
        skipped (user intent wins); an area an alert currently owns is
        re-driven by the alert's own finally block instead.

        Dimmed areas are skipped for the same reason manual ones are, and
        because a re-drive would silently destroy the dim: _activate_scene
        calls transition_to_scene, which clears `dimmed` and
        `previous_scene`. A room dimmed at 16:55 would jump to full scene
        brightness at 17:00, i.e. demand response making a room BRIGHTER as
        the shed starts, and again at 20:00. Dimming is a relative step with
        no stored level, so it cannot be re-applied after a re-drive; not
        re-driving is the only way to honour it. The lost shed coverage is
        small: a dimmed room already draws well under its scene brightness,
        and any later activation there sheds normally.

        Follower propagation is suppressed: the setter already re-drives
        every controller (followers included) with its own scene, so a
        leader's re-drive propagating its slug would overwrite a follower
        that is independently in a different scene.
        """
        # Drop the shed set BEFORE the skip below. `dr_shed_ids` means "what
        # the current activation shed for demand response", so once the flag
        # is off it describes nothing. The early return used to leave it
        # populated on manual/off/dimmed areas, and it is read by the
        # manual-detection bypasses in event_handlers (an on-report for a shed
        # bulb is let past the dimmed and circadian skips), so a stale set kept
        # changing behaviour long after the window closed. Harmless for areas
        # that do re-drive: both activation paths recompute it.
        #
        # NOT while an alert owns the area: execute_alert's finally block uses
        # a surviving shed set as its "a demand-response edge was deferred to
        # me" marker (alert.py, right after it clears _alert_active). Clearing
        # here would erase that marker and strand the shed bulbs off. That path
        # calls back in with _alert_active already False, so the set is cleared
        # then instead.
        if not self._demand_response_active() and not self._alert_active:
            self._dr_shed_ids = frozenset()
        await self._redrive()

    async def _redrive(self) -> None:
        """Re-apply the area's circadian or scene through its activation path.

        Off, manual and dimmed areas and one an alert owns are left alone,
        for the reasons reactivate_for_demand_response gives.
        """
        if self._state.is_off or self._state.is_manual or self._state.dimmed or self._alert_active:
            return
        if self._state.is_circadian:
            await self._activate_circadian(self._state.source)
        elif self._state.is_scene:
            await self._activate_scene(
                self._state.scene_slug,
                self._state.source,
                propagate_to_followers=False,
                yield_if_superseded=True,
            )

    def _hue_resource(self, entity_id: str) -> Any:
        """Return the Hue bridge's resource for the bulb, or None."""
        component = self.hass.data.get(LIGHT_COMPONENT)
        entity = component.get_entity(entity_id) if component is not None else None
        return getattr(entity, "resource", None)

    def light_streaming(self, entity_id: str) -> bool:
        """Whether the Hue bridge reports the bulb streaming to an entertainment
        area. It updates with the bulb's own report, so it holds even before a
        light_sync entity has turned on."""
        return getattr(self._hue_resource(entity_id), "entertainment_active", False) is True

    def _light_gamut(self, entity_id: str) -> color_util.GamutType | None:
        """Return the color gamut a Hue bridge reports for the bulb, if any."""
        color = getattr(self._hue_resource(entity_id), "color", None)
        if (gamut := getattr(color, "gamut", None)) is None:
            return None
        return color_util.GamutType(
            *(color_util.XYPoint(p.x, p.y) for p in (gamut.red, gamut.green, gamut.blue))
        )

    def state_matches_scene_target(
        self, entity_id: str, ha_state, target: dict | None = None
    ) -> bool:
        """Check whether a light's HA state matches the active scene target.

        Returns True if the light's current attributes are consistent with
        what the scene instructed (within tolerance for Hue bridge jitter).
        Returns False if no target exists for this light or if the values
        diverge, indicating a genuine manual override.
        """
        if target is None:
            target = self._active_scene_targets.get(entity_id)
        if target is None:
            return False

        target_on = target.get("state", "off") == "on"
        actual_on = ha_state.state == "on"

        if target_on != actual_on:
            return False

        if not target_on:
            return True  # both off, matches

        # Compare attributes with tolerances for Hue bridge jitter
        attrs = ha_state.attributes

        target_brightness = target.get("brightness")
        if target_brightness is not None:
            actual_brightness = attrs.get("brightness")
            if (
                actual_brightness is not None
                and abs(int(target_brightness) - int(actual_brightness)) > 10
            ):
                return False

        target_ct = target.get("color_temp_kelvin")
        if target_ct is not None:
            actual_ct = attrs.get("color_temp_kelvin")
            if actual_ct is not None and abs(int(target_ct) - int(actual_ct)) > 100:
                return False

        # Color: when the bulb's native color space is xy (Philips Hue and
        # similar), compare in xy. The hs ↔ xy round trip is lossy at the
        # edges of the bulb's gamut — e.g. an hs target of (0, 100), CIE
        # pure red, is outside Hue's gamut C, so the bridge clamps to its
        # red corner xy ≈ (0.6915, 0.3083); HA inverts that to hs ≈ (10.1,
        # 100), which used to exceed the 10° hue tolerance every time even
        # though the bulb was doing exactly what was asked.
        target_xy = target.get("xy_color")
        target_hs = target.get("hs_color")
        actual_xy = attrs.get("xy_color")
        actual_hs = attrs.get("hs_color")
        actual_is_xy_native = attrs.get("color_mode") == "xy" and actual_xy is not None

        effective_target_xy: tuple[float, float] | None = None
        if actual_is_xy_native:
            if target_xy is not None:
                effective_target_xy = (float(target_xy[0]), float(target_xy[1]))
            elif target_hs is not None:
                from homeassistant.util.color import color_hs_to_xy

                effective_target_xy = color_hs_to_xy(float(target_hs[0]), float(target_hs[1]))

        if effective_target_xy is not None and actual_xy is not None:
            # A target outside the bulb's gamut reads back as the gamut's
            # nearest point: hs (120, 100) green lands 0.047 from gamut C's
            # green corner, so compare against the bulb's own clamp too.
            expected = [effective_target_xy]
            if (gamut := self._light_gamut(entity_id)) is not None:
                expected.append(clamp_to_gamut(effective_target_xy, gamut))
            actual = (float(actual_xy[0]), float(actual_xy[1]))
            if all(math.dist(actual, point) > 0.025 for point in expected):
                return False
        elif target_hs is not None and actual_hs is not None:
            hue_diff = abs(float(target_hs[0]) - float(actual_hs[0]))
            hue_diff = min(hue_diff, 360 - hue_diff)
            sat_diff = abs(float(target_hs[1]) - float(actual_hs[1]))
            if hue_diff > 10 or sat_diff > 10:
                return False

        return True

    async def _activate_holiday_scene(
        self,
        source: ActivationSource = ActivationSource.USER,
        transition: float | None = None,
    ) -> None:
        holiday = self._get_holiday_mode()
        if holiday != HOLIDAY_MODE_NONE:
            await self._activate_scene(holiday, source, transition)

    async def _activate_holiday_ambient_scene(
        self,
        source: ActivationSource = ActivationSource.USER,
        transition: float | None = None,
    ) -> None:
        holiday = self._get_holiday_mode()
        if holiday != HOLIDAY_MODE_NONE:
            slug = self.area.holiday_ambient_slug(holiday)
            await self._activate_scene(slug, source, transition)

    async def _turn_off_all_lights(self, transition: float | None = None) -> None:
        tasks: list = []
        for light in self.area.all_lights:
            data: dict[str, Any] = {"entity_id": light.id}
            if transition is not None:
                data["transition"] = transition
            tasks.append(self._call_service("light.turn_off", **data))
        if tasks:
            await asyncio.gather(*tasks)

    async def _resolve_and_activate(
        self,
        action: SceneAction,
        source: ActivationSource = ActivationSource.USER,
        transition: float | None = None,
    ) -> None:
        if action.action == ActionType.NOOP:
            return
        if action.action == ActionType.ACTIVATE_SCENE:
            if action.scene_slug is not None:
                await self._activate_scene(action.scene_slug, source, transition)
        elif action.action == ActionType.ACTIVATE_HOLIDAY_SCENE:
            await self._activate_holiday_scene(source, transition)
        elif action.action == ActionType.ACTIVATE_HOLIDAY_AMBIENT_SCENE:
            await self._activate_holiday_ambient_scene(source, transition)
        elif action.action == ActionType.ACTIVATE_AMBIENCE_SCENE:
            if action.scene_slug is not None:
                await self._activate_scene(action.scene_slug, source, transition)
        elif action.action == ActionType.SET_SUN_POSITION:
            slug = resolve_sun_position(self._is_daylight_enabled())
            await self._activate_scene(slug, source, transition)
        elif action.action == ActionType.SET_SUN_POSITION_INVERTED:
            slug = resolve_sun_position_inverted(self._is_daylight_enabled())
            await self._activate_scene(slug, source, transition)

    def _selected_animation(self, scene_slug: str) -> tuple[str, AnimationConfig] | None:
        scene = self._get_scene_config(scene_slug)
        if scene is None or not scene.animations:
            return None
        toggles = self.hass.data.get(DOMAIN, {}).get("global")
        name = toggles.scene_animation(scene_slug) if toggles is not None else scene.animations[0]
        if name not in scene.animations or name not in self._global_config.animations:
            return None
        return name, self._global_config.animations[name]

    def _running_animation(self) -> tuple[str, AnimationConfig] | None:
        if self._closed or self._alert_active or self._state.dimmed or not self._state.is_scene:
            return None
        return self._selected_animation(self._state.scene_slug)

    def _animation_diagnostic(self) -> dict | None:
        animation = self._running_animation()
        if self._animation_name is None or animation is None:
            return None
        name, config = animation
        return {"name": name, "step": step_number(dt_util.utcnow().timestamp(), config.period)}

    def _start_animation(self, applied_step: int | None = None) -> None:
        animation = self._running_animation()
        if animation is None or self._animation_unsub is not None:
            return
        self._animation_name = animation[0]
        self._schedule_animation_boundary(self._animation_generation, animation[1], applied_step)

    def _stop_animation(self) -> None:
        self._animation_generation += 1
        self._animation_name = None
        for target in self._active_scene_targets.values():
            target.pop("animation_from", None)
            target.pop("animation_from_previous", None)
        if self._animation_unsub is not None:
            self._animation_unsub()
            self._animation_unsub = None

    def _schedule_animation_boundary(
        self, generation: int, config: AnimationConfig, applied_step: int | None = None
    ) -> None:
        if applied_step is None:
            applied_step = step_number(dt_util.utcnow().timestamp(), config.period)
        next_step = applied_step + 1

        @callback
        def tick(_now: datetime) -> None:
            if generation != self._animation_generation or self._running_animation() is None:
                return
            self._animation_unsub = None
            self._schedule_animation_boundary(generation, config)
            self.hass.async_create_task(self._animation_tick(generation))

        boundary = dt_util.utc_from_timestamp(next_step * config.period)
        now = dt_util.utcnow()
        if boundary <= now:
            self._animation_unsub = self.hass.loop.call_soon(tick, now).cancel
        else:
            self._animation_unsub = async_track_point_in_utc_time(self.hass, tick, boundary)

    async def _animation_tick(self, generation: int) -> None:
        animation = self._running_animation()
        if generation != self._animation_generation or animation is None:
            return
        if self._animation_tick_generation == generation:
            _LOGGER.debug("Area %s: previous animation tick still running, skipping", self.area.id)
            return
        self._animation_tick_generation = generation
        try:
            scene_slug = self._state.scene_slug
            previous = self._active_scene_targets
            targets = self._effective_scene_targets(scene_slug)
            self._dr_shed_ids = self._compute_scene_shed_ids(scene_slug)
            animated = animated_light_ids(
                self._scene_entities(scene_slug), self._cluster_entity_ids()
            )
            commanded = [eid for eid in animated if targets[eid].get("state") == "on"]
            now = time.monotonic()
            for eid, target in targets.items():
                if eid in commanded:
                    target["commanded_at"] = now
                    target["transition"] = animation[1].transition
                    target["animation_tick"] = True
                    previous_target = previous.get(eid, {})
                    if previous_target.get("state") == "on":
                        target["animation_from"] = {
                            key: value
                            for key, value in previous_target.items()
                            if key in COLOR_KEYS or key in {"state", "brightness"}
                        }
                        if "animation_from" in previous_target:
                            target["animation_from_previous"] = previous_target["animation_from"]
                else:
                    for key in (
                        "commanded_at",
                        "transition",
                        "animation_tick",
                        "animation_from",
                        "animation_from_previous",
                    ):
                        if key in previous.get(eid, {}):
                            target[key] = previous[eid][key]
            self._active_scene_targets = targets
            results = await asyncio.gather(
                *(
                    self._send_animation_light(eid, animation[1].transition, generation)
                    for eid in commanded
                ),
                return_exceptions=True,
            )
            for eid, result in zip(commanded, results, strict=True):
                if isinstance(result, Exception):
                    _LOGGER.warning(
                        "Area %s: animation update of %s failed: %s", self.area.id, eid, result
                    )
        finally:
            if self._animation_tick_generation == generation:
                self._animation_tick_generation = None

    async def _send_animation_light(
        self, entity_id: str, transition: float, generation: int
    ) -> None:
        if generation != self._animation_generation or self._running_animation() is None:
            return
        await self._apply_light_state(entity_id, self._active_scene_targets[entity_id], transition)

    async def async_scene_animation_changed(
        self, scene_slug: str, *, previous_option: str | None = None
    ) -> None:
        """Apply the global choice or a reloaded animation to the active scene."""
        scene = self._get_scene_config(scene_slug)
        should_apply = self._animation_reload_pending or bool(scene and scene.animations)
        if (
            not should_apply
            or self._closed
            or self._alert_active
            or self._state.dimmed
            or not self._state.is_scene
            or self._state.scene_slug != scene_slug
        ):
            return
        animation = self._selected_animation(scene_slug)
        if previous_option is not None and not self._animation_reload_pending:
            previous_name = (
                previous_option if scene and previous_option in scene.animations else None
            )
            if previous_name == (animation[0] if animation is not None else None):
                return
        await self._activate_scene(
            scene_slug,
            self._state.source,
            animation[1].transition if animation is not None else DEFAULT_ON_TRANSITION_SECONDS,
            propagate_to_followers=False,
            yield_if_superseded=True,
        )

    # ── Circadian helpers ──────────────────────────────────────────────

    def _circadian_scene_light_ids(self) -> frozenset[str]:
        """The active visual scene's circadian: true lights, less the bulbs
        shed for demand response, and less clusters while demand response is
        active.

        Empty unless the area is in a visual scene and not dimmed. Derived
        from the configuration and the current slug rather than stored, so it
        is right after a restart, a reload or a last_scene select change.
        """
        if not self._state.is_scene or self._state.dimmed:
            return frozenset()
        scene = self._get_scene_config(self._state.scene_slug)
        if scene is None:
            return frozenset()
        ids = scene.circadian_light_ids - self._dr_shed_ids
        if self._demand_response_active():
            ids -= self._cluster_entity_ids()
        return ids

    def _circadian_driven_lights(self) -> list[LightConfig]:
        """The lights the adjuster drives: all of them in the circadian
        scene, the circadian: true lights in a visual scene, none otherwise."""
        if self._state.is_circadian:
            return self.area.all_lights
        ids = self._circadian_scene_light_ids()
        return [light for light in self.area.all_lights if light.id in ids]

    def _stamp_circadian_targets(self) -> None:
        """Mark the active scene's circadian targets as just commanded, so the
        adjuster leaves the activation's own on-echo alone instead of cutting
        its fade short."""
        now = time.monotonic()
        for entity_id, target in self._active_scene_targets.items():
            if target.get("circadian"):
                self._circadian_commanded_at[entity_id] = now

    def _start_circadian(self) -> None:
        """Connect the adjuster to the clock's tick, its grouped lights and
        its groups' sleep entities. Idempotent.

        The listeners do not depend on the area's event_handlers flag.
        """
        if self._closed or self._circadian_unsubs:
            return
        self._circadian_unsubs.append(
            async_dispatcher_connect(self.hass, SIGNAL_CIRCADIAN_TICK, self._circadian_tick)
        )
        light_ids = [light.id for light in self.area.all_lights if light.circadian_group]
        if light_ids:
            self._circadian_unsubs.append(
                async_track_state_change_event(self.hass, light_ids, self._on_circadian_light_event)
            )
        sleep_ids = {
            group.sleep_entity for group in self.area.circadian_groups if group.sleep_entity
        }
        if sleep_ids:
            self._circadian_unsubs.append(
                async_track_state_change_event(
                    self.hass, sorted(sleep_ids), self._on_circadian_sleep_event
                )
            )

    def _stop_circadian(self) -> None:
        """Disconnect the adjuster. Idempotent.

        Every caller is leaving circadian or suspending it (dim), so the
        kelvin router is deactivated first: a reconcile it has queued must
        not drive route lights against the incoming state. _sync_kelvin_router
        re-registers the router whenever the area (re)enters circadian.
        """
        if self._kelvin_router is not None:
            self._kelvin_router.deactivate()
        self._circadian_generation += 1
        for unsub in self._circadian_unsubs:
            unsub()
        self._circadian_unsubs.clear()

    async def async_end_alert(self, cancel: asyncio.Event | None = None) -> None:
        """Hand the area back from an alert and bring its lights up to date.

        A tick still in flight is waited for first, up to a bound, with the
        alert still owning the area so its remaining commands are dropped.
        Then the kelvin router forgets its route. Route commands that
        finished while the alert ran may have left that route out of step
        with the lights the alert restored, so the next sync derives the
        route from the lights again and sends what is needed.

        A manual action during that wait sets ``cancel``. It has already
        handed the area back, and nothing here may replay the old scene over
        it.
        """
        if self._circadian_tick_done is not None:
            # asyncio.wait neither raises on timeout nor cancels the tick.
            await asyncio.wait({self._circadian_tick_done}, timeout=CIRCADIAN_SETTLE_SECONDS)
        if cancel is not None and cancel.is_set():
            return
        self._alert_active = False
        if self._kelvin_router is not None:
            self._kelvin_router.deactivate()
        if self.demand_response_active or self.dr_shed_ids:
            # A demand-response edge deferred to this alert
            # (reactivate_for_demand_response skips alert-owning areas)
            # may have arrived mid-alert OR just before the alert
            # started, so a changed-during-alert comparison would miss
            # the pre-alert flip. Instead, re-drive the area through its
            # normal activation path whenever the flag is active (the
            # shed must be re-asserted over the alert's restore, and a
            # restore-less pattern can leave shed bulbs on) or a stale
            # shed set is still tracked (the flag went off, so those
            # bulbs must be relit). Only an inactive flag with nothing
            # shed skips the re-drive: the snapshot restore already
            # produced the correct state.
            await self.reactivate_for_demand_response()
        else:
            # Restarts an adjuster a reload stopped mid-alert, and brings the
            # restored lights to the current values, sleep changes included.
            await self.async_resume_circadian()
            await self.async_scene_animation_changed(self.current_scene)

    async def async_resume_circadian(self) -> None:
        """Restart the adjuster of an area that is already in circadian, or
        in a visual scene with circadian lights, and bring its lights that are
        on to the current values, without turning on lights that are off.
        Runs at startup, after a reload and when an alert ends.

        In circadian the router adopts the route that is lit, so syncing it
        does not turn on route lights that are off. The shed set is refreshed
        next, since no router reconcile does that for an area without routes.
        A visual scene has no router, and its shed set comes from the scene.
        The tick then sends.
        """
        if self._closed or self._alert_active or self._state.dimmed:
            return
        if self._state.is_circadian:
            self._start_circadian()
            if self._kelvin_router is not None:
                self._kelvin_router.adopt_current_state()
            await self.recompute_and_apply_circadian_dr()
        elif self._circadian_scene_light_ids():
            self._start_circadian()
        else:
            return
        # An alert's steps and restore overwrote the lights since the
        # adjuster last commanded them, so no echo is pending.
        self._circadian_commanded_at.clear()
        values = self._circadian_values()
        if values is not None:
            await self._circadian_tick(values)

    @callback
    def _on_circadian_light_event(self, event: Event[EventStateChangedData]) -> None:
        """A light the adjuster drives that comes on gets the current values at once."""
        new_state = event.data["new_state"]
        old_state = event.data["old_state"]
        if new_state is None or new_state.state != STATE_ON:
            return
        if old_state is not None and old_state.state == STATE_ON:
            return
        if self._closed or self._alert_active or self._recently_commanded(new_state.entity_id):
            return
        lights = [
            light for light in self._circadian_driven_lights() if light.id == new_state.entity_id
        ]
        self._send_circadian_now(lights, CIRCADIAN_INITIAL_TRANSITION_SECONDS)

    @callback
    def _on_circadian_sleep_event(self, event: Event[EventStateChangedData]) -> None:
        """A sleep entity's state changed: re-send its groups' lights that are on."""
        new_state = event.data["new_state"]
        old_state = event.data["old_state"]
        new_value = new_state.state if new_state is not None else None
        old_value = old_state.state if old_state is not None else None
        if new_value == old_value:
            return
        if self._closed or self._alert_active:
            return
        lights = [
            light
            for light in self._circadian_driven_lights()
            if (group := self.area.circadian_group_for_light(light)) is not None
            and group.sleep_entity == event.data["entity_id"]
        ]
        self._send_circadian_now(lights, CIRCADIAN_INITIAL_TRANSITION_SECONDS)

    def refresh_circadian_brightness(self) -> None:
        """Re-send the lights that are on after the global minimum brightness
        reduction changed. Unlike a tick, this neither waits behind a tick in
        flight nor skips lights inside the echo window, so a second change
        made seconds after the first still reaches them."""
        if not self.circadian_running or self._closed or self._alert_active:
            return
        self._send_circadian_now(
            self._circadian_driven_lights(), self._global_config.circadian.transition
        )

    def _send_circadian_now(self, lights: list[LightConfig], transition: float) -> None:
        """Send these lights the current values from a state listener."""
        values = self._circadian_values()
        if lights and values is not None:
            self.hass.async_create_task(
                self._send_circadian_logged(lights, values, transition, self._circadian_generation)
            )

    def _recently_commanded(self, entity_id: str) -> bool:
        """Whether the adjuster commanded this light within the echo window."""
        commanded_at = self._circadian_commanded_at.get(entity_id)
        return (
            commanded_at is not None
            and time.monotonic() - commanded_at < CIRCADIAN_COMMAND_ECHO_SECONDS
        )

    async def _circadian_tick(self, values: CircadianValues) -> None:
        """Bring every adjustable light that is on to the clock's values."""
        if not self.circadian_running or self._alert_active:
            return
        generation = self._circadian_generation
        if self._circadian_tick_generation == generation:
            _LOGGER.debug("Area %s: previous circadian tick still running, skipping", self.area.id)
            return
        self._circadian_tick_generation = generation
        done = self._circadian_tick_done = self.hass.loop.create_future()
        try:
            if self._state.is_circadian:
                await self._sync_kelvin_router()
                if not self.circadian_running or self._alert_active:
                    # The area left circadian, or an alert took it, while the
                    # router was reconciling.
                    return
            lights = [
                light
                for light in self._circadian_driven_lights()
                if not self._recently_commanded(light.id)
            ]
            # Wait for every send before releasing the guard, so one failure
            # cannot let the next tick overlap the sends still in flight.
            await self._send_circadian_logged(
                lights, values, self._global_config.circadian.transition, generation
            )
        finally:
            done.set_result(None)
            if self._circadian_tick_generation == generation:
                self._circadian_tick_generation = None

    async def _send_circadian_logged(
        self,
        lights: list[LightConfig],
        values: CircadianValues,
        transition: float,
        generation: int,
    ) -> None:
        """Send the values to each of these lights that is on and adjustable,
        logging failures instead of raising."""
        results = await asyncio.gather(
            *(
                self._send_circadian_if_on(light, values, transition, generation)
                for light in lights
            ),
            return_exceptions=True,
        )
        for light, result in zip(lights, results, strict=True):
            if isinstance(result, Exception):
                _LOGGER.warning(
                    "Area %s: circadian update of %s failed: %s",
                    self.area.id,
                    light.id,
                    result,
                )

    async def _send_circadian_if_on(
        self, light: LightConfig, values: CircadianValues, transition: float, generation: int
    ) -> None:
        # Checked when the queued send starts, so a light switched off or
        # shed since it was queued is not turned back on.
        state = self.hass.states.get(light.id)
        if state is None or state.state != STATE_ON or not self._circadian_adjustable(light):
            return
        payload = self._circadian_payload(light, values, self._scene_circadian_stanza(light.id))
        if payload is not None:
            await self._send_circadian(payload, transition, generation)

    def _scene_circadian_stanza(self, entity_id: str) -> Mapping[str, Any] | None:
        """The active visual scene's configured stanza for this light, which
        may carry brightness bounds. Read from the configuration, as
        _circadian_scene_light_ids is, so it is right after a reload."""
        if not self._state.is_scene:
            return None
        scene = self._get_scene_config(self._state.scene_slug)
        return (scene.entities or {}).get(entity_id) if scene is not None else None

    def _circadian_adjustable(self, light: LightConfig) -> bool:
        """Whether the adjuster may send this light circadian values.

        False for a light without a group or type, a bulb shed for demand
        response, a cluster while demand response is active (its turn_on
        would relight shed members through the aggregate), and in circadian a
        route light outside the router's active route (an outgoing bulb still
        reports on mid-crossfade). Routes run only in circadian.
        """
        if not light.circadian_group or not light.circadian_type:
            return False
        if light.id in self._dr_shed_ids:
            return False
        if light.is_cluster and self._demand_response_active():
            return False
        routes = self.area.circadian_kelvin_routes
        if routes is None or not self._state.is_circadian:
            return True
        ids = self._expand_cluster_ids([light.id])
        if not ids & self._expand_cluster_ids(routes.all_route_lights):
            return True
        return ids <= self._expand_cluster_ids(
            routes.routes[self._active_route_index(routes)].lights
        )

    async def async_turn_on_route_light(
        self, entity_id: str, transition: float, generation: int
    ) -> None:
        """Turn on a kelvin route light for the router. A light with a group
        and type gets its group's values, and any other light is only
        switched on."""
        light = next((light for light in self.area.all_lights if light.id == entity_id), None)
        values = self._circadian_values()
        payload = (
            self._circadian_payload(light, values)
            if light is not None and values is not None
            else None
        ) or {"entity_id": entity_id}
        await self._send_circadian(payload, transition, generation)

    async def _send_circadian(
        self, payload: dict[str, Any], transition: float, generation: int
    ) -> None:
        await self.async_circadian_call(
            generation, "light.turn_on", transition=transition, **payload
        )

    async def async_circadian_call(self, generation: int, service: str, **kwargs: Any) -> None:
        """Send a light command for the adjuster of `generation`, or for the
        kelvin router reconciling under it.

        The check runs as the queued command starts, which can be a loop
        iteration after it was queued. By then the adjuster may have stopped
        or restarted (a reload), or an alert may own the area.
        """
        if (
            generation != self._circadian_generation
            or not self.circadian_running
            or self._alert_active
        ):
            return
        if service == "light.turn_on":
            self._circadian_commanded_at[kwargs["entity_id"]] = time.monotonic()
        await self._call_service(service, **kwargs)

    @property
    def circadian_generation(self) -> int:
        return self._circadian_generation

    # ── Brightness/dimming helpers (D2, D3) ────────────────────────────

    def _brightness_step_pct(self) -> int:
        """Return the per-area brightness step percentage."""
        return self.area.brightness_step_pct or BRIGHTNESS_STEP_DEFAULT

    def _individual_light_ids(self) -> list[str]:
        """Every physical bulb in the area, in declaration order.

        Cluster members are appended so an area that declares a zone without
        also listing its members as individual `lights` still resolves to real
        bulbs. Anything carrying members is treated as a cluster and never
        included itself, whichever list it was declared under: a declared zone
        nested inside another zone's `members` is dropped here and contributes
        its own members through its own entry instead.
        """
        clusters = {light.id for light in self.area.all_lights if light.is_cluster}
        candidates = [light.id for light in self.area.lights]
        for light in self.area.all_lights:
            candidates.extend(light.members)
        ordered: list[str] = []
        seen: set[str] = set()
        for entity_id in candidates:
            if entity_id in clusters or entity_id in seen:
                continue
            seen.add(entity_id)
            ordered.append(entity_id)
        return ordered

    def _on_light_entity_ids(self) -> list[str]:
        """Return IDs of the area's physical bulbs that are currently 'on'.

        Cluster entities are deliberately excluded. A zone aggregate reports
        `on` while any single member is lit, and Home Assistant resolves
        brightness_step_pct against the zone's averaged brightness before
        forwarding one absolute brightness to every member. Stepping a zone
        would therefore relight its dark members and flatten the lit ones to a
        common level, so raise/lower always addresses the bulbs directly.
        """
        return [
            entity_id
            for entity_id in self._individual_light_ids()
            if (st := self.hass.states.get(entity_id)) and st.state == "on"
        ]

    @staticmethod
    def _reported_level(st: State | None) -> int | None:
        """A bulb's reported brightness, 0 when it is not on, and None when it
        is on but reports no brightness, as an on/off light does."""
        if st is None or st.state != STATE_ON:
            return 0
        return st.attributes.get("brightness")

    def _stepping_brightness(
        self, entity_id: str, now: float
    ) -> tuple[int | None, frozenset[int | None]]:
        """The level a raise/lower press steps a lit bulb from, and the levels
        a step from it replaces.

        The level is the bulb's reported one, unless this controller sent it a
        step within BRIGHTNESS_STEP_REPORT_GRACE_SECONDS, with no activation
        since, and the bulb still reports a level from before that step. Then
        the reports are in flight and the level sent is the better guess. Two
        quick presses can both land before the first report, which is why
        every level the chain of steps has replaced counts as stale, not just
        the last.
        """
        reported = self._reported_level(self.hass.states.get(entity_id))
        sent = self._brightness_steps_sent.get(entity_id)
        if (
            sent is not None
            and sent.activation_seq == self._activation_seq
            and now - sent.sent_at < BRIGHTNESS_STEP_REPORT_GRACE_SECONDS
            and reported in sent.replaced
        ):
            return sent.level, sent.replaced | {sent.level}
        return reported, frozenset({reported})

    def _lit_light_levels(
        self, now: float
    ) -> tuple[dict[str, tuple[int, frozenset[int | None]]], list[str]]:
        """The lit bulbs a press steps, as {entity: (level, replaced)} for
        bulbs with a brightness, and a list of those without one. A bulb that
        still reports on after a step turned it off is left out of both.
        """
        levels: dict[str, tuple[int, frozenset[int | None]]] = {}
        unlevelled: list[str] = []
        for entity_id in self._on_light_entity_ids():
            level, replaced = self._stepping_brightness(entity_id, now)
            if level is None:
                unlevelled.append(entity_id)
            elif level > 0:
                levels[entity_id] = (level, replaced)
        return levels, unlevelled

    @callback
    def _on_brightness_step_report(self, event: Event[EventStateChangedData]) -> None:
        """Forget a bulb's step once the bulb reports anything but a level the
        step replaced: the level sent, or one someone else set."""
        entity_id = event.data["entity_id"]
        sent = self._brightness_steps_sent.get(entity_id)
        if sent is not None and self._reported_level(event.data["new_state"]) not in sent.replaced:
            del self._brightness_steps_sent[entity_id]

    def _listen_for_brightness_step_reports(self) -> None:
        """Follow the area's bulbs, again whenever a reload changes them."""
        entity_ids = self._individual_light_ids()
        if self._closed or entity_ids == self._brightness_step_listened_ids:
            return
        if self._brightness_step_unsub is not None:
            self._brightness_step_unsub()
        self._brightness_step_unsub = async_track_state_change_event(
            self.hass, entity_ids, self._on_brightness_step_report
        )
        self._brightness_step_listened_ids = entity_ids

    async def _send_brightness_step(self, entity_id: str, step: _BrightnessStep) -> None:
        """Send one bulb's step, and forget it if the command fails, so the
        next press steps from what the bulb reports."""
        self._brightness_steps_sent[entity_id] = step
        try:
            if step.level == 0:
                await self._call_service("light.turn_off", entity_id=entity_id)
            else:
                await self._call_service(
                    "light.turn_on", entity_id=entity_id, brightness=step.level
                )
        except Exception:
            if self._brightness_steps_sent.get(entity_id) is step:
                del self._brightness_steps_sent[entity_id]
            raise

    @staticmethod
    async def _send_brightness_commands(calls: Iterable[Awaitable[None]]) -> None:
        """Wait for every command of a press, then raise the first failure.

        Raising as soon as one fails would release the press lock while the
        others are still in flight, and the next press's commands could then
        land before them.
        """
        results = await asyncio.gather(*calls, return_exceptions=True)
        for result in results:
            if isinstance(result, BaseException):
                raise result

    async def _step_on_lights_pct(self, delta_pct: int) -> None:
        """Step every currently-on light in the area by one press.

        The brightest lit bulb moves by delta_pct of full brightness, and every
        other lit bulb is scaled by the same factor, so the area dims and
        brightens as one and the lights keep their brightness relative to each
        other. A fixed step for every bulb would take most of the light out of
        a dim bulb while barely touching a bright one. Each level is clamped to
        1..255, except that a lower press that takes the brightest bulb to 0
        turns every lit bulb off, as the fixed step did. Bulbs that report no
        brightness still get a plain brightness_step_pct.
        """
        now = time.monotonic()
        levels, unlevelled = self._lit_light_levels(now)
        self._listen_for_brightness_step_reports()
        calls = [
            self._call_service("light.turn_on", entity_id=entity_id, brightness_step_pct=delta_pct)
            for entity_id in unlevelled
        ]
        if levels:
            brightest = max(level for level, _ in levels.values())
            target = brightest + round(255 * delta_pct / 100)
            factor = max(0, target) / brightest
            _LOGGER.debug(
                "Area %s: brightness step delta_pct=%s brightest=%s factor=%.3f",
                self.area.id,
                delta_pct,
                brightest,
                factor,
            )
            for entity_id, (level, replaced) in levels.items():
                new_level = 0 if target <= 0 else max(1, min(255, round(level * factor)))
                step = _BrightnessStep(replaced, new_level, now, self._activation_seq)
                calls.append(self._send_brightness_step(entity_id, step))
        if calls:
            await self._send_brightness_commands(calls)

    def _scene_bulb_ids(self, scene_slug: str) -> list[str]:
        """The physical bulbs a scene turns on, in a deterministic order.

        Membership is resolved the same way the apply path resolves it, so a
        stored snapshot or an inline `entities:` block decides it where one
        exists and `scenes:`/`group_exclude` decide it otherwise. Zones are
        expanded to their members and dropped, so the result only ever names
        real bulbs. A snapshot may name a bulb the area never declared; those
        are kept, sorted after the declared ones.
        """
        targets = self._resolve_raw_scene_targets(scene_slug)
        on_ids = self._expand_cluster_ids(
            eid for eid, state in targets.items() if state.get("state", "off") == "on"
        )
        on_ids -= {light.id for light in self.area.all_lights if light.is_cluster}
        declared = [eid for eid in self._individual_light_ids() if eid in on_ids]
        return declared + sorted(on_ids.difference(declared))

    async def _set_lights_to_pct(self, pct: int, entity_ids: list[str]) -> None:
        """Turn on the given lights at an absolute brightness percentage.

        Unlike a step adjustment (which only touches lights already on), this
        also lights bulbs that are currently off, so a dark area comes up at
        its minimum dimming level. Callers pass the restored scene's bulbs, so
        lights that scene leaves out stay dark.

        Under demand response, only the kept lights come up. The shed tail is
        explicitly turned OFF so a bulb a preceding scene activation lit does
        not survive the shed, and tracking is updated to match: _dr_shed_ids
        becomes this shed set and the shed ids carry off-targets so manual
        detection and self-heal treat them as intended-off.
        """
        brightness = max(1, min(255, round(255 * pct / 100)))
        if self._demand_response_active():
            ordered = [light.id for light in self.area.lights]
            shed = demand_response_shed_ids(ordered, entity_ids)
            shed_set = set(shed)
            kept = [eid for eid in entity_ids if eid not in shed_set]
            self._dr_shed_ids = frozenset(shed_set)
            now = time.monotonic()
            for eid in shed:
                self._active_scene_targets[eid] = {
                    "state": "off",
                    "commanded_at": now,
                    "transition": 0.0,
                }
            tasks = [
                self._call_service("light.turn_on", entity_id=eid, brightness=brightness)
                for eid in kept
            ]
            tasks += [self._call_service("light.turn_off", entity_id=eid) for eid in shed]
            if tasks:
                await asyncio.gather(*tasks)
            return
        if entity_ids:
            await asyncio.gather(
                *[
                    self._call_service("light.turn_on", entity_id=eid, brightness=brightness)
                    for eid in entity_ids
                ]
            )

    # ── Night-mode timer/fade helpers (D6) ─────────────────────────────

    def _motion_off_timer(self) -> TimerHandle:
        """Return the motion-off timer appropriate to current night mode."""
        return self._motion_night_timer if self._night_mode else self._motion_timer

    def _occupancy_off_duration(self) -> float:
        """Return the occupancy timeout duration appropriate to night mode."""
        if self._night_mode:
            return self._occupancy_night_off_duration_seconds
        return self._occupancy_off_duration_seconds

    def _motion_fade_seconds(self) -> float:
        """Fadeout for motion/occupancy timer expiry (per D6 night override)."""
        if self._night_mode and self.area.night_fadeout_seconds is not None:
            return self.area.night_fadeout_seconds
        return self._motion_fadeout_seconds

    def _manual_fade_seconds(self) -> float:
        """Fadeout for explicit off (remote off, off scene)."""
        return self._manual_fadeout_seconds

    # ── Main action methods ───────────────────────────────────────────

    async def lighting_on(
        self,
        source: ActivationSource = ActivationSource.USER,
        on_sequence: list[str] | None = None,
    ) -> None:
        """Handle 'on' action with scene cycling logic.

        When *on_sequence* is provided (a remote's ``buttons.on``), it
        replaces the night and circadian start of the default cycle; see
        ``determine_on_sequence_action``.
        """
        _LOGGER.debug(
            "Area %s: lighting_on source=%s current_scene=%s dimmed=%s sequence=%s",
            self.area.id,
            source.value,
            self._state.scene_slug,
            self._state.dimmed,
            on_sequence,
        )
        if source in MANUAL_SOURCES:
            self._manual_takeover()

        # Scenario A: if we're transitioning from off/ambient → on and
        # have a leader with a concrete on-scene we also define, mirror
        # the leader instead of running our own cycle logic. A remote's
        # own on sequence takes precedence over the leader.
        if not on_sequence and (self._state.is_off or self.is_ambient_like):
            hint = self._resolve_leader_on_slug()
            if hint is not None:
                _LOGGER.debug(
                    "Area %s: mirroring leader %s scene %s",
                    self.area.id,
                    self.leader.area.id if self.leader else "?",
                    hint,
                )
                await self._activate_scene(hint, source)
                return

        from_motion = source == ActivationSource.MOTION

        if on_sequence and not from_motion and not self._state.dimmed:
            action = determine_on_sequence_action(
                current_scene=self._state.scene_slug,
                scene_slugs=self.area.scene_slugs,
                holiday_mode=self._get_holiday_mode(),
                on_sequence=on_sequence,
            )
        else:
            action = determine_on_action(
                current_scene=self._state.scene_slug,
                scene_slugs=self.area.scene_slugs,
                dimmed=self._state.dimmed,
                triggered_by_motion=from_motion,
                motion_override_ambient=self._motion_override_ambient,
                holiday_mode=self._get_holiday_mode(),
                night_mode=self._night_mode,
                current_source=self._state.source.value,
            )
        _LOGGER.debug(
            "Area %s: on_decision action=%s target_scene=%s",
            self.area.id,
            action.action.name,
            getattr(action, "scene_slug", None),
        )

        if action.action == ActionType.NOOP:
            return

        # If restoring from dimmed, restore the previous scene
        if self._state.dimmed:
            previous = self._state.clear_dimmed()
            if previous and previous in self.area.scene_slugs:
                await self._activate_scene(previous, source)
                return
            # Fall through to default cycling if no valid previous

        await self._resolve_and_activate(action, source)

    async def lighting_off(
        self,
        source: ActivationSource = ActivationSource.USER,
    ) -> None:
        """Handle 'off' action (remote off button, off scene activation).

        Applies the manual fade duration so the user gets a graceful
        turn-off rather than an abrupt snap. Distinct from
        lighting_off_fade which uses the motion fade.
        """
        _LOGGER.debug(
            "Area %s: lighting_off source=%s current_scene=%s",
            self.area.id,
            source.value,
            self._state.scene_slug,
        )
        if source in MANUAL_SOURCES:
            self._manual_takeover()
        holiday = self._get_holiday_mode()
        action = determine_off_action(
            current_scene=self._state.scene_slug,
            source=self._state.source.value,
            ambient_zone_enabled=self._is_ambient_zone_enabled(),
            area_ambience_enabled=self._ambience_enabled,
            holiday_mode=holiday,
            ambient_scene_mode=self._get_ambient_scene_mode(),
            has_ambient_scene=self.area.has_ambient_scene,
            holiday_ambient_slug=self.area.holiday_ambient_slug(holiday),
            moody_target=self._moody_target(),
        )
        _LOGGER.debug(
            "Area %s: off_decision action=%s target_scene=%s",
            self.area.id,
            action.action.name,
            getattr(action, "scene_slug", None),
        )
        ambient_fallback = (
            action.action == ActionType.ACTIVATE_SCENE and action.scene_slug == "ambient"
        ) or action.action in AMBIENCE_ACTIONS
        effective_source = ActivationSource.AMBIENCE if ambient_fallback else source
        await self._resolve_and_activate(
            action,
            effective_source,
            transition=self._manual_fade_seconds(),
        )

    async def lighting_off_fade(
        self,
        source: ActivationSource = ActivationSource.USER,
    ) -> None:
        """Handle fading off (motion/occupancy timer)."""
        _LOGGER.debug(
            "Area %s: lighting_off_fade source=%s current_scene=%s fade=%.1fs",
            self.area.id,
            source.value,
            self._state.scene_slug,
            self._motion_fade_seconds(),
        )
        if source in MANUAL_SOURCES:
            self._manual_takeover()
        self._stop_circadian()

        holiday = self._get_holiday_mode()
        action = determine_off_fade_action(
            current_scene=self._state.scene_slug,
            source=self._state.source.value,
            ambient_zone_enabled=self._is_ambient_zone_enabled(),
            area_ambience_enabled=self._ambience_enabled,
            holiday_mode=holiday,
            ambient_scene_mode=self._get_ambient_scene_mode(),
            has_ambient_scene=self.area.has_ambient_scene,
            holiday_ambient_slug=self.area.holiday_ambient_slug(holiday),
            moody_target=self._moody_target(),
        )
        _LOGGER.debug(
            "Area %s: off_fade_decision action=%s target_scene=%s",
            self.area.id,
            action.action.name,
            getattr(action, "scene_slug", None),
        )
        ambient_fallback = (
            action.action == ActionType.ACTIVATE_SCENE and action.scene_slug == "ambient"
        ) or action.action in AMBIENCE_ACTIONS
        effective_source = ActivationSource.AMBIENCE if ambient_fallback else source
        await self._resolve_and_activate(
            action,
            effective_source,
            transition=self._motion_fade_seconds(),
        )

    async def lighting_force_off(
        self,
        source: ActivationSource = ActivationSource.USER,
    ) -> None:
        """Force off, bypassing ambient/holiday fallback logic.

        Used by the global 'lights out' workflow: caller has already
        decided the area must go dark regardless of ambience configuration,
        per-area ambience_enabled, holiday mode, or ambient_scene_mode.
        """
        _LOGGER.debug(
            "Area %s: lighting_force_off source=%s current_scene=%s",
            self.area.id,
            source.value,
            self._state.scene_slug,
        )
        if source in MANUAL_SOURCES:
            self._manual_takeover()
        await self._activate_scene(SCENE_OFF_INTERNAL, source)

    async def lighting_favorite(
        self,
        source: ActivationSource = ActivationSource.USER,
        favorite_cycle: list[str] | None = None,
    ) -> None:
        """Handle 'favorite' action.

        When *favorite_cycle* is provided it overrides the default
        holiday/night cycling.  A single ``scene.`` entry calls
        ``scene.turn_on``; bare slugs cycle through the list on
        repeated presses.
        """
        _LOGGER.debug(
            "Area %s: lighting_favorite source=%s current_scene=%s cycle=%s",
            self.area.id,
            source.value,
            self._state.scene_slug,
            favorite_cycle,
        )
        if source in MANUAL_SOURCES:
            self._manual_takeover()

        if favorite_cycle:
            if len(favorite_cycle) == 1 and favorite_cycle[0].startswith("scene."):
                entity_id = favorite_cycle[0]
                _LOGGER.debug(
                    "Area %s: favorite override → scene.turn_on %s",
                    self.area.id,
                    entity_id,
                )
                await self._call_service("scene.turn_on", entity_id=entity_id)
                return

            try:
                idx = favorite_cycle.index(self._state.scene_slug)
                target = favorite_cycle[(idx + 1) % len(favorite_cycle)]
            except ValueError:
                target = favorite_cycle[0]

            _LOGGER.debug(
                "Area %s: favorite override → activate %s",
                self.area.id,
                target,
            )
            await self._activate_scene(target, source)
            return

        action = determine_favorite_action(
            current_scene=self._state.scene_slug,
            scene_slugs=self.area.scene_slugs,
            holiday_mode=self._get_holiday_mode(),
        )
        _LOGGER.debug(
            "Area %s: favorite_decision action=%s target_scene=%s",
            self.area.id,
            action.action.name,
            getattr(action, "scene_slug", None),
        )
        await self._resolve_and_activate(action, source)

    async def lighting_circadian(
        self,
        source: ActivationSource = ActivationSource.USER,
    ) -> None:
        """Activate circadian mode (public method, called by service)."""
        _LOGGER.debug(
            "Area %s: lighting_circadian source=%s",
            self.area.id,
            source.value,
        )
        if source in MANUAL_SOURCES:
            self._manual_takeover()
        self._activation_seq += 1
        self._active_scene_targets = {}
        await self._activate_circadian(source)

    async def lighting_raise(self) -> None:
        """Raise brightness (D2).

        Only lights that are currently on are stepped up. If no lights are
        on, every light in the area is brought up to the minimum (step)
        brightness instead (shared with lighting_lower).
        """
        _LOGGER.debug(
            "Area %s: lighting_raise current_scene=%s dimmed=%s",
            self.area.id,
            self._state.scene_slug,
            self._state.dimmed,
        )
        await self._adjust_brightness(+1)

    async def lighting_lower(self) -> None:
        """Lower brightness (D2).

        Only lights that are currently on are stepped down. If no lights are
        on, every light in the area is brought up to the minimum (step)
        brightness instead (shared with lighting_raise).
        """
        _LOGGER.debug(
            "Area %s: lighting_lower current_scene=%s dimmed=%s",
            self.area.id,
            self._state.scene_slug,
            self._state.dimmed,
        )
        await self._adjust_brightness(-1)

    async def _adjust_brightness(self, sign: int) -> None:
        """Shared raise/lower brightness logic (D2).

        - If any lights in the area are currently on, only those are stepped
          by the per-area brightness step (sign = +1 raise, -1 lower); lights
          that are off stay off.
        - If no lights are on, the remembered scene's lights are turned on at
          the minimum (step) brightness, restoring that scene for color/state
          context. Raise and lower behave identically here.
        """
        self._manual_takeover()
        # Presses run one at a time, so their commands land in order. A press
        # whose commands never return must not hold up every later one, so the
        # wait is bounded.
        try:
            async with asyncio.timeout(BRIGHTNESS_STEP_LOCK_TIMEOUT_SECONDS):
                await self._brightness_step_lock.acquire()
            locked = True
        except TimeoutError:
            _LOGGER.warning(
                "Area %s: previous raise/lower still running after %s s, not waiting for it",
                self.area.id,
                BRIGHTNESS_STEP_LOCK_TIMEOUT_SECONDS,
            )
            locked = False
        try:
            # Again, for whatever started while this press waited its turn.
            self._manual_takeover()
            await self._adjust_brightness_locked(sign)
        finally:
            if locked:
                self._brightness_step_lock.release()

    async def _adjust_brightness_locked(self, sign: int) -> None:
        step = self._brightness_step_pct()

        levels, unlevelled = self._lit_light_levels(time.monotonic())
        if not levels and not unlevelled:
            await self._bring_dark_area_to_min(step)
            return

        if self.circadian_running:
            self._stop_circadian()

        # Mark dimmed BEFORE stepping. The step's own state echoes can be
        # classified while this coroutine is still awaiting the service calls,
        # and manual detection reads an unflagged divergence from the scene
        # target as drift and heals it straight back, so the dim would not
        # stick. Setting the flag first means the echoes arrive to a guard
        # that is already in place.
        if not self._state.is_manual:
            self._stop_animation()
            self._state.mark_dimmed()
            self._notify_state_change()

        await self._step_on_lights_pct(sign * step)

    async def _bring_dark_area_to_min(self, step: int) -> None:
        """Light a fully-dark area to its minimum dimming level (D2).

        Restores scene context for color and next-`on`-press behavior, then
        brings that scene's bulbs up to the step brightness and marks the area
        dimmed. Used by both raise and lower when no lights are on. Lights the
        restored scene leaves out stay dark, which is why the remembered scene
        is worth carrying across the room going off.
        """
        target_scene = self._state.previous_scene
        if target_scene and target_scene in self.area.scene_slugs:
            await self._activate_scene(target_scene, ActivationSource.USER)
        elif self._state.is_scene and self._state.scene_slug in self.area.scene_slugs:
            # Nominally in a concrete scene but physically dark: restore it.
            await self._activate_scene(self._state.scene_slug, ActivationSource.USER)
        else:
            await self.lighting_on()
        # Suspend circadian AFTER restoring scene context, mirroring what
        # _adjust_brightness does before stepping. It cannot be done earlier:
        # the restore above starts the adjuster whenever the remembered scene
        # is circadian or has circadian lights, and in circadian re-arms the
        # kelvin router. Without this the area would end up dimmed with
        # circadian live. The router's next reconcile would then drive route
        # lights with no user action behind it, and circadian would re-push
        # brightness over the dim just asked for.
        if self.circadian_running:
            self._stop_circadian()
        # Read the slug AFTER restoring: lighting_on picks the scene itself.
        # An empty set means the restored scene lights nothing here (an `off`
        # scene, or one whose bulbs are all excluded), and dim-up must still
        # light the room rather than leave it dark.
        entity_ids = self._scene_bulb_ids(self._state.scene_slug)
        if not entity_ids:
            entity_ids = self._individual_light_ids()
        # Mark dimmed BEFORE commanding: the bulbs' state echoes must find the
        # dimmed flag already set, or manual detection and self-heal read the
        # dim as scene drift and undo it.
        self._stop_animation()
        self._state.mark_dimmed()
        await self._set_lights_to_pct(step, entity_ids)
        self._notify_state_change()

    # ── Event handlers ────────────────────────────────────────────────

    async def handle_scene_activated(
        self, scene_slug: str, transition: float | None = None
    ) -> None:
        """External scene.turn_on detected. Track which scene is now active.

        Any transition away from circadian stops the circadian adjuster
        so it doesn't keep fighting the externally-activated scene. The
        targets are stamped as just commanded, with the call's transition,
        so the lights get the same settling grace as any other activation.
        """
        _LOGGER.debug(
            "Area %s: handle_scene_activated scene=%s",
            self.area.id,
            scene_slug,
        )
        if scene_slug == SCENE_OFF_INTERNAL:
            return
        self._manual_takeover()
        # A new claim, so an in-flight activation that yields to newer ones
        # (demand response, linked motion) does not commit over this.
        self._activation_seq += 1
        was_held = self._scene_holds_occupancy
        # External activation defaults to USER source
        if scene_slug == "circadian":
            self._active_scene_targets = {}
            self._state.transition_to_circadian(ActivationSource.USER)
            self._dr_shed_ids = self._compute_circadian_shed_ids()
            self._start_circadian()
        elif scene_slug == "off":
            self._active_scene_targets = {}
            self._dr_shed_ids = frozenset()
            self._stop_circadian()
            self._state.transition_to_off(ActivationSource.USER)
        else:
            self._stop_circadian()
            self._active_scene_targets = self._effective_scene_targets(scene_slug)
            animation = self._selected_animation(scene_slug)
            self._stamp_targets_with_command_metadata(
                DEFAULT_ON_TRANSITION_SECONDS if transition is None else transition
            )
            self._dr_shed_ids = self._compute_scene_shed_ids(scene_slug)
            self._state.transition_to_scene(scene_slug, ActivationSource.USER)
            self._start_animation(
                step_number(dt_util.utcnow().timestamp(), animation[1].period)
                if animation is not None
                else None
            )
            self._stamp_circadian_targets()
            if self._circadian_scene_light_ids():
                self._start_circadian()
        self._sync_occupancy_hold(was_held)
        self._notify_state_change()
        await self._sync_kelvin_router()

    def all_lights_off(self) -> bool:
        """Whether no light in the area reads on."""
        return not any(
            (st := self.hass.states.get(light.id)) is not None and st.state == STATE_ON
            for light in self.area.all_lights
        )

    def lights_settling_until(self) -> float | None:
        """The monotonic time by which every light the active scene turned on
        has had its fade and the report grace, if one is still inside it.

        A scene swap turns some lights off and others on, and the off reports
        can arrive before the on reports. Until then the area only looks dark.
        """
        now = time.monotonic()
        deadlines = [
            target["commanded_at"] + target.get("transition", 0.0) + MANUAL_DETECTION_GRACE_SECONDS
            for target in self._active_scene_targets.values()
            if target.get("state") == "on"
            and "commanded_at" in target
            and not target.get("animation_tick")
        ]
        latest = max(deadlines, default=None)
        return latest if latest is not None and latest > now else None

    @property
    def lights_off_recheck_pending(self) -> bool:
        """Whether a recheck is scheduled that no activation has superseded."""
        return (
            self._lights_off_recheck_handle is not None
            and self._lights_off_recheck_seq == self._activation_seq
        )

    def recheck_lights_off_at(self, deadline: float) -> None:
        """Check again at the deadline whether the area is really dark."""
        if self._lights_off_recheck_handle is not None:
            self._lights_off_recheck_handle.cancel()
        self._lights_off_recheck_seq = self._activation_seq
        self._lights_off_recheck_handle = self.hass.loop.call_at(
            self.hass.loop.time() + max(0.0, deadline - time.monotonic()),
            self._run_lights_off_recheck,
        )

    def _run_lights_off_recheck(self) -> None:
        self._lights_off_recheck_handle = None
        if self._closed or self._state.is_off or self.light_sync_active:
            return
        # An activation since then owns the area. Its own off reports
        # schedule a recheck if it needs one.
        if self._activation_seq != self._lights_off_recheck_seq:
            return
        # The alert puts the lights back as it found them, off ones included.
        if self._alert_active:
            self.recheck_lights_off_at(time.monotonic() + RECOVERED_OFF_RECHECK_SECONDS)
            return
        if (settle_at := self.lights_settling_until()) is not None:
            self.recheck_lights_off_at(settle_at)
            return
        if self.all_lights_off():
            self.hass.async_create_task(self.handle_lights_all_off())

    async def handle_lights_all_off(self) -> None:
        """All lights in area turned off externally.

        Cancels any running timers so they can't fire into an already-off
        area (README §4 "All lights externally turned off" bullet 3).
        """
        _LOGGER.debug("Area %s: handle_lights_all_off", self.area.id)
        self._stop_animation()
        self._active_scene_targets = {}
        self._dr_shed_ids = frozenset()
        self._clear_scene_drift_issue()
        self._state.transition_to_off(ActivationSource.USER)
        self._stop_circadian()
        self._motion_timer.cancel()
        self._motion_night_timer.cancel()
        self._occupancy_timer.cancel()
        if self._heal_selfcheck_handle is not None:
            self._heal_selfcheck_handle.cancel()
            self._heal_selfcheck_handle = None
        self._notify_state_change()
        await self._sync_kelvin_router()

    def _manual_takeover(self) -> None:
        """Someone changed the area by hand, from a remote, the app, a scene
        or a service: motion no longer owns it, and an alert in progress
        stops where it is without restoring anything.

        Only the motion timers are cancelled. The occupancy timer keeps
        running, so the area still turns off once the room is empty.
        """
        self._takeover_seq += 1
        self._stop_animation()
        self._motion_timer.cancel()
        self._motion_night_timer.cancel()
        if self._alert_cancels:
            _LOGGER.debug("Area %s: manual action stops the alert", self.area.id)
            for cancel in self._alert_cancels:
                cancel.set()
            self._alert_cancels.clear()
            # Hand the area back now, so the action's own commands and the
            # circadian adjuster are not suppressed as alert traffic. The
            # router forgets its route, as at the end of an alert, because
            # the alert's commands may have left it out of step.
            self._alert_active = False
            if self._kelvin_router is not None:
                self._kelvin_router.deactivate()

    async def handle_manual_light_change(self, force_when_dimmed: bool = False) -> None:
        """A light was manually adjusted outside the scene system.

        Stops the circadian adjuster so it doesn't overwrite the user's
        manual change with circadian values at the next tick.

        While the area is dimmed the latch is normally skipped: the
        raise/lower stepping itself diverges from scene targets, and this
        guard also covers the race where a step's own state echo is
        classified before the dimmed flag lands. Callers pass
        force_when_dimmed=True when the trigger can never be a brightness
        step, e.g. a bulb with an off target (shed for demand response)
        manually relit while the area is dimmed.
        """
        _LOGGER.debug(
            "Area %s: handle_manual_light_change current_scene=%s dimmed=%s",
            self.area.id,
            self._state.scene_slug,
            self._state.dimmed,
        )
        if force_when_dimmed or not self._state.dimmed:
            self._manual_takeover()
            self._stop_circadian()
            self._state.transition_to_manual()
            self._enforce_occupancy_timer()
            self._notify_state_change()
            await self._sync_kelvin_router()
            from .area_state import LeaderReason

            self._propagate_to_followers(None, LeaderReason.MANUAL)

    def _schedule_post_settle_selfcheck(self, transition: float | None) -> None:
        """Schedule one verification at the scene's settle point to catch a
        glitch that landed *during* the fade (which the event path ignores as
        'still settling'). Superseded by the next scene command.

        Uses loop.call_later, like TimerHandle, to match this component's
        existing timer pattern. `shutdown()` cancels it.
        """
        if self._heal_selfcheck_handle is not None:
            self._heal_selfcheck_handle.cancel()
            self._heal_selfcheck_handle = None
        if self._closed or not self._scene_self_heal or not self._active_scene_targets:
            return
        delay = (transition or 0.0) + MANUAL_DETECTION_GRACE_SECONDS + 1.0
        self._heal_selfcheck_handle = self.hass.loop.call_later(
            delay, self._run_post_settle_selfcheck
        )

    @property
    def light_sync_active(self) -> bool:
        """Whether a light sync entity owns the area's lights.

        True while one is on, and after the last turns off until the scene
        has been re-applied (handle_light_sync_ended).
        """
        return self._light_sync_end_handle is not None or self._any_on(
            self.area.light_sync_entity_ids
        )

    @callback
    def handle_light_sync_ended(self) -> None:
        """Re-apply the area's scene once a light sync has stopped.

        The Hue bridge puts back the state the lights had before the stream
        started. That is not the scene if someone picked another one
        mid-stream, so the scene is re-applied after
        MANUAL_DETECTION_GRACE_SECONDS, which also covers the restore's own
        reports arriving after the entity turned off.
        """
        if self._closed or self._any_on(self.area.light_sync_entity_ids):
            return
        self._hold_light_sync()

    def _hold_light_sync(self) -> None:
        if self._light_sync_end_handle is not None:
            self._light_sync_end_handle.cancel()
        self._light_sync_end_handle = self.hass.loop.call_later(
            MANUAL_DETECTION_GRACE_SECONDS, self._end_light_sync
        )

    def _end_light_sync(self) -> None:
        self._light_sync_end_handle = None
        # A sync that started again in the meantime ends with its own off.
        if self._closed or self._any_on(self.area.light_sync_entity_ids):
            return
        # Hold through an alert, which restores the streamed state when it
        # ends. Hold while bulbs still stream, which covers an entity that went
        # unavailable mid-stream, unless an entity reads off: then a bulb's
        # streaming flag is stale.
        sensors_off = any(self._get_state(e) == STATE_OFF for e in self.area.light_sync_entity_ids)
        if self._alert_active or (
            not sensors_off and any(self.light_streaming(light.id) for light in self.area.lights)
        ):
            self._hold_light_sync()
            return
        # The all-off check stood down during the sync. A re-applied scene
        # lights the area again, but a skipped one would be left claiming
        # lights the restore turned off. Hold while lights an activation just
        # turned on have yet to report.
        skipped = self._state.is_manual or self._state.dimmed
        if skipped and not self._state.is_off and self.all_lights_off():
            if self.lights_settling_until() is not None:
                self._hold_light_sync()
                return
            _LOGGER.info("Area %s: light sync ended with the lights off", self.area.id)
            self.hass.async_create_task(self.handle_lights_all_off())
            return
        _LOGGER.info("Area %s: light sync ended, re-applying %s", self.area.id, self.current_scene)
        # The restore may have lit another route than the router last sent,
        # so it derives the route again, as after an alert.
        if self._kelvin_router is not None:
            self._kelvin_router.deactivate()
        self.hass.async_create_task(self._redrive())

    def _heal_suppressed(self) -> str | None:
        """Why scene self-heal must stand down right now, or None.

        Mirrors the manual-detection suppressions in event_handlers, which
        the heal paths must honour for the same reasons:

        - A reload can turn self-heal off after a heal was scheduled.
        - An alert owns the area's lights for the length of its pattern, and
          restores them itself afterwards. Healing mid-pattern re-asserts scene
          brightness over the flashes and swallows the alert.
        - A dimmed area sits below its scene targets by definition, so every
          bulb reads as diverged. Healing that is precisely the dim not
          sticking.
        - A light sync, such as a Hue Sync Box, streams colours to the lights.
          Healing fights the stream, and the scene is re-applied once it ends.

        Returned as a reason string so the caller can log which one applied.
        """
        if not self._scene_self_heal:
            return "self-heal disabled"
        if self._alert_active:
            return "alert active"
        if self._state.dimmed:
            return "area dimmed"
        if self.light_sync_active:
            return "light sync active"
        return None

    def _run_post_settle_selfcheck(self) -> None:
        """Fire the scheduled check: re-assert any on-target bulb that
        diverged from its scene target during the fade. A circadian target is
        skipped: the curve has moved on from its activation payload."""
        self._heal_selfcheck_handle = None
        if self._closed or self._state.is_off or self._state.is_manual:
            return
        if (reason := self._heal_suppressed()) is not None:
            _LOGGER.debug(
                "Area %s: post-settle self-check skipped (%s)",
                self.area.id,
                reason,
            )
            return
        for entity_id, target in list(self._active_scene_targets.items()):
            if target.get("state") != "on" or target.get("circadian"):
                continue
            commanded_at = target.get("commanded_at")
            if (
                target.get("animation_tick")
                and commanded_at is not None
                and time.monotonic()
                < commanded_at + (target.get("transition") or 0.0) + MANUAL_DETECTION_GRACE_SECONDS
            ):
                continue
            st = self.hass.states.get(entity_id)
            if st is None or st.state != STATE_ON:
                continue
            if not self.state_matches_scene_target(entity_id, st):
                self.hass.async_create_task(
                    self.handle_scene_drift_reassert(entity_id, "post_settle")
                )

    async def handle_scene_drift_reassert(self, entity_id: str, reason: str) -> None:
        """Re-assert a single bulb's active scene target after a glitch.

        Subject to the loop cap: after SCENE_HEAL_MAX_ATTEMPTS heals within
        SCENE_HEAL_ATTEMPT_WINDOW_SECONDS, give up — latch manual and raise a
        Repairs issue instead of re-asserting again.

        Re-checks the suppressions here rather than trusting the caller: heals
        are dispatched as tasks, so an alert or a dim can begin between the
        decision to heal and this coroutine actually running. A circadian
        target is never re-asserted, since its payload would fight the curve.
        """
        target = self._active_scene_targets.get(entity_id)
        if target is None or target.get("state") != "on" or target.get("circadian"):
            return

        suppressed = self._heal_suppressed()
        if suppressed is None and self.light_streaming(entity_id):
            suppressed = "light streaming"
        if suppressed is not None:
            _LOGGER.debug(
                "Area %s: scene-heal of %s skipped (%s)",
                self.area.id,
                entity_id,
                suppressed,
            )
            return

        now = time.monotonic()
        stamps = [
            t
            for t in self._heal_attempts.get(entity_id, [])
            if now - t < SCENE_HEAL_ATTEMPT_WINDOW_SECONDS
        ]
        if len(stamps) >= SCENE_HEAL_MAX_ATTEMPTS:
            _LOGGER.warning(
                "Area %s: scene-heal gave up on %s after %d attempts; latching manual",
                self.area.id,
                entity_id,
                len(stamps),
            )
            self._raise_scene_drift_issue(entity_id)
            await self.handle_manual_light_change()
            return

        stamps.append(now)
        self._heal_attempts[entity_id] = stamps
        _LOGGER.info(
            "Area %s: healed scene drift entity=%s reason=%s",
            self.area.id,
            entity_id,
            reason,
        )
        # Instant re-assert. Re-stamp commanded_at=now and transition=0 so the
        # heal command's own state echo lands inside the per-entity grace
        # window and isn't misread as a fresh divergence.
        await self._apply_light_state(entity_id, target, transition=None)
        # A scene activated during the await has replaced the targets, and
        # this one must not overwrite the new scene's entry.
        if self._active_scene_targets.get(entity_id) is not target:
            return
        self._active_scene_targets[entity_id] = {
            **target,
            "commanded_at": now,
            "transition": 0.0,
        }
        self._active_scene_targets[entity_id].pop("animation_tick", None)

    def _raise_scene_drift_issue(self, entity_id: str) -> None:
        from homeassistant.helpers import issue_registry as ir

        ir.async_create_issue(
            self.hass,
            DOMAIN,
            f"{SCENE_DRIFT_ISSUE_ID}_{self.area.id}",
            is_fixable=False,
            is_persistent=False,
            severity=ir.IssueSeverity.WARNING,
            translation_key=SCENE_DRIFT_ISSUE_ID,
            translation_placeholders={"area": self.area.name, "entity": entity_id},
        )

    def _clear_scene_drift_issue(self) -> None:
        from homeassistant.helpers import issue_registry as ir

        ir.async_delete_issue(self.hass, DOMAIN, f"{SCENE_DRIFT_ISSUE_ID}_{self.area.id}")
        self._heal_attempts.clear()

    async def handle_motion_on(self) -> None:
        _LOGGER.debug(
            "Area %s: handle_motion_on current_scene=%s source=%s",
            self.area.id,
            self._state.scene_slug,
            self._state.source.value,
        )
        self._last_motion_event = "motion_on"
        self._motion_on_seq += 1
        self._motion_timer.cancel()
        self._motion_night_timer.cancel()

        if self.area.linked_motion:
            local_scene, remote_activations = self._resolve_linked_motion()
            await self._activate_scene(local_scene, ActivationSource.MOTION)
            await self._activate_linked_areas(remote_activations)
        else:
            await self.lighting_on(source=ActivationSource.MOTION)

        self._notify_state_change()

    async def handle_motion_off(self) -> None:
        """Start the motion-off timer appropriate to night mode (D6).

        Reads the CURRENT duration from the controller's mutable
        _motion_off_duration_seconds / _motion_night_off_duration_seconds
        fields (not the TimerHandle's construction-time default), so
        user edits to the corresponding number entity take effect on
        the next motion event.

        Only starts the timer if motion actually owns the current state.
        Without this guard, a sensor shared between motion and occupancy
        would unconditionally start the motion timer on any off event —
        even when motion lighting is disabled or the area is in a non-motion
        state (e.g. manual, user-activated scene).
        """
        _LOGGER.debug(
            "Area %s: handle_motion_off state_source=%s night_mode=%s",
            self.area.id,
            self._state.source.value,
            self._night_mode,
        )
        self._last_motion_event = "motion_off"
        if self._state.source != ActivationSource.MOTION:
            return
        if self._night_mode:
            self._motion_timer.cancel()
            self._motion_night_timer.start(
                duration=self._motion_night_off_duration_seconds,
            )
        else:
            self._motion_night_timer.cancel()
            self._motion_timer.start(
                duration=self._motion_off_duration_seconds,
            )
        self._notify_state_change()

    def _resolve_linked_motion(self) -> tuple[str, list[_LinkedActivation]]:
        """Resolve linked_motion mappings based on remote area states.

        Returns:
            (local_scene, remote activations), excluding mappings whose
            remote_scene is None.
        """
        if not self.area.linked_motion:
            return "circadian", []

        controllers = self.hass.data.get(DOMAIN, {}).get("controllers", {})
        local_scene = "circadian"
        remote_activations: list[_LinkedActivation] = []

        for link in self.area.linked_motion:
            remote_ctrl = controllers.get(link.remote_area)
            if remote_ctrl is None:
                _LOGGER.warning(
                    "Area %s: linked_motion references unknown area %s",
                    self.area.id,
                    link.remote_area,
                )
                continue

            remote_scene = remote_ctrl.current_scene
            mapping = link.resolve(remote_scene)
            local_scene = mapping.local_scene
            # A remote area still applying a scene may be about to leave the
            # one just read, so it gets no linked scene this time.
            if mapping.remote_scene is not None and not remote_ctrl._activations_in_flight:
                remote_activations.append(
                    _LinkedActivation(
                        link.remote_area,
                        mapping.remote_scene,
                        remote_scene,
                        remote_ctrl._activation_seq,
                    )
                )

        return local_scene, remote_activations

    async def _activate_linked_areas(self, remote_activations: list[_LinkedActivation]) -> None:
        """Activate scenes in remote areas via their controllers.

        The activations were resolved before the local scene was applied, and
        applying it yields to the event loop. A remote area that something
        else activated in the meantime is left alone, so a remote press is not
        overwritten by a linked scene that cleanup would later turn off.

        Merges into ``_linked_activated_scenes`` rather than replacing it. A
        later motion event can resolve to no remote activation — e.g. the remote
        area is already in the linked scene, so its mapping returns
        ``remote_scene=None`` — and that must NOT discard a still-pending
        activation, or ``_cleanup_linked_areas`` would have nothing to turn off
        and the remote area would be stranded on. Stale entries are harmless:
        cleanup only acts when the remote area is still in the recorded scene,
        and it removes each entry it processes.

        The remote activation yields to any newer one, and the entry is
        recorded only if the linked scene actually committed.
        """
        controllers = self.hass.data.get(DOMAIN, {}).get("controllers", {})

        for activation in remote_activations:
            remote_ctrl = controllers.get(activation.remote_area_id)
            if remote_ctrl is None:
                continue
            if (
                remote_ctrl._activation_seq != activation.remote_activation_seq
                or remote_ctrl._activations_in_flight
                or remote_ctrl.current_scene != activation.resolved_from
            ):
                _LOGGER.debug(
                    "Area %s: skipping linked %s in %s, which changed since it was resolved",
                    self.area.id,
                    activation.remote_scene,
                    activation.remote_area_id,
                )
                continue
            await remote_ctrl._activate_scene(
                activation.remote_scene,
                ActivationSource.LINKED,
                yield_if_superseded=True,
            )
            if (
                remote_ctrl.current_scene == activation.remote_scene
                and remote_ctrl._state.source == ActivationSource.LINKED
            ):
                self._linked_claim_seq += 1
                self._linked_activated_scenes[activation.remote_area_id] = (
                    activation.remote_scene,
                    self._linked_claim_seq,
                )

    async def _cleanup_linked_areas(self) -> None:
        """Deactivate remote areas still in the scene linked motion gave them.

        A remote area someone has since put in that same scene by hand is
        theirs, so the source must still be LINKED. An entry whose remote area
        is applying a scene stays for the next cleanup, since that activation
        may end in the linked scene again. Every other entry is removed just
        before it is processed, so an entry that motion replaces while cleanup
        awaits, or that cleanup has not reached when it raises, stays too.
        """
        controllers = self.hass.data.get(DOMAIN, {}).get("controllers", {})

        for remote_area_id, entry in list(self._linked_activated_scenes.items()):
            if self._linked_activated_scenes.get(remote_area_id) != entry:
                continue
            remote_ctrl = controllers.get(remote_area_id)
            if remote_ctrl is not None and remote_ctrl._activations_in_flight:
                continue
            del self._linked_activated_scenes[remote_area_id]
            if remote_ctrl is None:
                continue
            if (
                remote_ctrl.current_scene == entry[0]
                and remote_ctrl._state.source == ActivationSource.LINKED
            ):
                await remote_ctrl._activate_scene(
                    "off_internal",
                    ActivationSource.LINKED,
                    yield_if_superseded=True,
                )

    def _enforce_occupancy_timer(self) -> None:
        """Enforce occupancy timer invariant.

        The timer runs whenever the area is active (not off/ambient, and
        not in a scene with occupancy_timeout: false) and no occupancy
        sensor is currently on. Only starts the timer if it's not already
        running — scene-to-scene transitions don't reset the countdown.
        Called after every scene transition.
        """
        if not self._occupancy_timeout_applies:
            self._occupancy_timer.cancel()
            return
        if not self.area.occupancy_light_sensor_ids:
            return
        if self._occupancy_timer.is_active:
            return  # Already running — don't reset on scene changes
        any_sensor_on = any(
            (s := self.hass.states.get(sid)) is not None and s.state == "on"
            for sid in self.area.occupancy_light_sensor_ids
        )
        if not any_sensor_on:
            self._start_occupancy_timer()

    def _start_occupancy_timer(self) -> None:
        """Arm the occupancy timer, respecting the enable flags.

        Single choke-point for every start so the per-area and global
        `occupancy_timeout_enabled` gates live in one place. Cancels
        remain independent of the flags.
        """
        if not self._occupancy_timeout_enabled:
            _LOGGER.debug(
                "Area %s: occupancy timer start suppressed (timeout disabled)",
                self.area.id,
            )
            return
        toggles = self.hass.data.get(DOMAIN, {}).get("global")
        if toggles is not None and not toggles.occupancy_timeout_enabled:
            _LOGGER.debug(
                "Area %s: occupancy timer start suppressed (global timeout disabled)",
                self.area.id,
            )
            return
        self._occupancy_timer.start(duration=self._occupancy_off_duration())

    async def handle_occupancy_on(self) -> None:
        _LOGGER.debug("Area %s: handle_occupancy_on", self.area.id)
        self._occupancy_timer.cancel()
        self._notify_state_change()

    async def handle_occupancy_off(self) -> None:
        _LOGGER.debug(
            "Area %s: handle_occupancy_off current_scene=%s",
            self.area.id,
            self._state.scene_slug,
        )
        if not self._occupancy_timeout_applies:
            return
        # Restart timer with full duration (sensor cleared, countdown resets)
        self._start_occupancy_timer()
        self._notify_state_change()

    async def handle_occupancy_lights_on(self) -> None:
        _LOGGER.debug("Area %s: handle_occupancy_lights_on", self.area.id)
        self._enforce_occupancy_timer()

    async def handle_occupancy_lights_off(self) -> None:
        _LOGGER.debug("Area %s: handle_occupancy_lights_off", self.area.id)
        self._occupancy_timer.cancel()

    def cancel_occupancy_timer(self) -> None:
        """Cancel any running occupancy timer without firing lights-off.

        Used by the global occupancy master switch on disable. Notifies
        listeners and schedules a persistence save (mirroring the
        per-area setter) so the cleared deadline does not survive a
        restart and re-arm a phantom timer via restore_timers().
        """
        self._occupancy_timer.cancel()
        self._notify_state_change()

    def enforce_occupancy_timer(self) -> None:
        """Public wrapper: re-evaluate whether the occupancy timer should arm.

        Used by the global occupancy master switch on enable.
        """
        self._enforce_occupancy_timer()

    async def handle_ambient_enabled(self) -> None:
        """Ambient mode enabled (zone or area). Activate ambient scene if off.

        An area with no ambient scene stays off unless a holiday scene applies.
        """
        _LOGGER.debug(
            "Area %s: handle_ambient_enabled current_scene=%s",
            self.area.id,
            self._state.scene_slug,
        )
        if not self._state.is_off:
            return
        target = self._ambience_target()
        if target is not None:
            await self._activate_scene(target, ActivationSource.AMBIENCE)

    async def handle_ambient_scene_changed(self, old_mode: str | None = None) -> None:
        """input_select.ambient_scene changed from *old_mode*: move a scene
        ambience or a holiday change lit to the new mode's scene, or off when
        the mode has none here. An off area that *old_mode* left dark lights
        the new mode's scene while its ambience is on. Leaves alone a scene
        someone picked and an area someone turned off."""
        _LOGGER.debug(
            "Area %s: handle_ambient_scene_changed current_scene=%s source=%s",
            self.area.id,
            self._state.scene_slug,
            self._state.source.value,
        )
        # A mode change while the lights were applying read the state from
        # before the move, so settle again on the mode as it is now. Stop
        # once nothing moves or a newer activation claims the area; each
        # further pass needs the mode to have changed again meanwhile.
        mode = old_mode
        while True:
            move = self._ambient_scene_move(mode)
            if move is None:
                return
            mode = self._get_ambient_scene_mode()
            seq = self._activation_seq
            await self._move_automatic_scene(*move)
            if self._activation_seq != seq + 1:
                return

    def _ambient_scene_move(
        self, old_mode: str | None
    ) -> tuple[str | None, ActivationSource] | None:
        """Where a change of ambient scene mode from *old_mode* moves this
        area, as (target, source), or None to leave it."""
        if self._state.was_ambient_activated:
            return self._ambience_target(), self._state.source
        if self._holiday_owned:
            return self._holiday_target(self._get_state(HOLIDAY_MODE_ENTITY)), self._state.source
        if (
            old_mode is not None
            and self._state.is_off
            and self._ambience_enabled
            and self._is_ambient_zone_enabled()
            and self._ambience_target(old_mode) is None
        ):
            target = self._ambience_target()
            if target is not None:
                return target, ActivationSource.AMBIENCE
        return None

    async def _move_automatic_scene(self, target: str | None, source: ActivationSource) -> None:
        """Move a scene ambience or a holiday change lit to *target*, or off
        for None. Yields to anything that claims the area meanwhile."""
        target = target or SCENE_OFF_INTERNAL
        if target != self._state.scene_slug:
            await self._activate_scene(target, source, yield_if_superseded=True)

    @property
    def _holiday_owned(self) -> bool:
        """Whether a holiday change lit the area's holiday-role scene."""
        slug = self._state.scene_slug
        return (
            slug in HOLIDAY_SCENES or slug in HOLIDAY_AMBIENT_SCENES or slug in HOLIDAY_MOODY_SCENES
        ) and self._state.source == ActivationSource.HOLIDAY

    def _holiday_target(self, raw_mode: str) -> str | None:
        """The scene a change to holiday *raw_mode* lights here, or None.

        In moody mode, the holiday's moody scene where the area has one and
        nothing elsewhere. Otherwise the holiday's ambient scene.
        """
        if (
            self._get_ambient_scene_mode() == AMBIENT_SCENE_MODE_MOODY
            and raw_mode in HOLIDAY_SCENES
        ):
            return self.area.holiday_moody_slug(raw_mode)
        mode = self._area_holiday(raw_mode)
        return None if mode == HOLIDAY_MODE_NONE else self.area.holiday_ambient_slug(mode)

    async def handle_ambient_disabled(self) -> None:
        """Ambient mode disabled. Only turn off if it was activated by ambience."""
        _LOGGER.debug(
            "Area %s: handle_ambient_disabled was_ambient_activated=%s",
            self.area.id,
            self._state.was_ambient_activated,
        )
        if not self._state.was_ambient_activated:
            return
        await self._activate_scene(SCENE_OFF_INTERNAL, ActivationSource.AMBIENCE)

    async def handle_holiday_changed(self, mode: str) -> None:
        """Holiday mode changed."""
        _LOGGER.debug(
            "Area %s: handle_holiday_changed mode=%s current_scene=%s source=%s",
            self.area.id,
            mode,
            self._state.scene_slug,
            self._state.source.value,
        )
        if self._state.was_ambient_activated and self._state.scene_slug in HOLIDAY_MOODY_SCENES:
            # An ambience moody scene belongs to the holiday it shows.
            await self._move_automatic_scene(self._ambience_target(), ActivationSource.AMBIENCE)
            return
        target = self._holiday_target(mode)
        in_holiday = self._holiday_owned
        if target is not None:
            # Light the holiday's scene if the area is off, or if a holiday
            # change lit the (different) scene it shows, so the area tracks
            # the holiday rather than reverting a person's choice.
            if self._state.is_off or (in_holiday and self._state.scene_slug != target):
                await self._activate_scene(target, ActivationSource.HOLIDAY)
        elif in_holiday:
            # Holiday disabled, or no scene for it here: turn off only what
            # a holiday change lit.
            await self._activate_scene(SCENE_OFF_INTERNAL, ActivationSource.HOLIDAY)

    async def handle_leader_change(
        self,
        leader: AreaLightingController,
        new_slug: str | None,
        reason,
    ) -> None:
        """Apply a leader's state transition to this follower (Scenario B).

        Follower is left alone when off, ambient-like, or in manual mode.
        For concrete scene activations, follower activates the same slug
        if it has one; missing slugs are logged and skipped.
        For OFF/AMBIENT leader transitions, follower only follows when
        configured via follow_leader_deactivation. MANUAL never propagates.

        `reason` is a LeaderReason enum; imported locally to avoid
        cluttering the top of the module with feature-specific types.
        """
        from .area_state import LeaderReason

        # A notification queued before a reload rewired or removed this follower.
        if self._closed or leader is not self.leader:
            return

        _LOGGER.debug(
            "Area %s: handle_leader_change leader=%s reason=%s slug=%s follower_state=%s",
            self.area.id,
            self.leader.area.id if self.leader else None,
            reason.value,
            new_slug,
            self._state.state.value,
        )

        if self._state.is_off:
            return
        if self.is_ambient_like:
            return
        if self._state.is_manual:
            return

        if reason is LeaderReason.SCENE_ACTIVATED:
            if new_slug is None or new_slug not in self.area.scene_slugs:
                # Holiday scenes are defined area by area, so a missing one is expected
                _LOGGER.log(
                    logging.DEBUG if new_slug in HOLIDAY_SCENES else logging.WARNING,
                    "Area %s: leader %s activated scene %s but follower has "
                    "no such scene; skipping",
                    self.area.id,
                    self.leader.area.id if self.leader else "?",
                    new_slug,
                )
                return
            await self._activate_scene(new_slug, ActivationSource.LEADER)
            return

        if reason is LeaderReason.OFF:
            if not self.area.follow_leader_deactivation:
                return
            await self._activate_scene(SCENE_OFF_INTERNAL, ActivationSource.LEADER)
            return

        if reason is LeaderReason.AMBIENT:
            if not self.area.follow_leader_deactivation:
                return
            # A follower with no ambient scene turns off instead
            slug = "ambient" if self.area.has_ambient_scene else SCENE_OFF_INTERNAL
            await self._activate_scene(slug, ActivationSource.LEADER)
            return

        # LeaderReason.MANUAL: always no-op

    # ── Timer callbacks ────────────────────────────────────────────────

    async def _on_motion_timer(self) -> None:
        _LOGGER.debug("Area %s: motion timer expired", self.area.id)
        motion_on_seq = self._motion_on_seq
        takeover_seq = self._takeover_seq
        await self._cleanup_linked_areas()
        if self._motion_on_seq != motion_on_seq:
            # Motion came back while cleanup awaited, so the room is occupied.
            return
        if self._takeover_seq != takeover_seq:
            # Someone took the area over while cleanup awaited.
            return
        await self.lighting_off_fade(source=ActivationSource.MOTION)
        if self._motion_on_seq == motion_on_seq:
            return
        from .event_handlers import motion_may_light

        # Motion that came while the fade awaited was judged against the
        # scene being faded and did nothing. Handle it again now that the
        # fade is done, if a sensor still reads on, nothing else is applying
        # a scene, and the motion handler would still accept it. A reload
        # during the fade can remove the sensors or the handlers.
        if (
            self.area.event_handlers
            and not self._activations_in_flight
            and any(
                (s := self.hass.states.get(sid)) is not None and s.state == STATE_ON
                for sid in self.area.motion_light_motion_sensor_ids or ()
            )
            and motion_may_light(self.hass, self)
        ):
            await self.handle_motion_on()

    async def _on_occupancy_timer(self) -> None:
        _LOGGER.debug("Area %s: occupancy timer expired", self.area.id)
        if not self._occupancy_timeout_applies:
            return
        toggles = self.hass.data.get(DOMAIN, {}).get("global")
        if toggles is not None and not toggles.occupancy_timeout_enabled:
            _LOGGER.debug(
                "Area %s: occupancy timer expiry suppressed (global timeout disabled)",
                self.area.id,
            )
            return
        await self.lighting_off_fade(source=ActivationSource.OCCUPANCY)

    # ── Cleanup ────────────────────────────────────────────────────────

    @property
    def closed(self) -> bool:
        return self._closed

    def shutdown(self, *, persist: bool = False) -> None:
        """Close the controller. With `persist`, first save its state without
        timer deadlines, so an area added back later fires no stale timer."""
        if persist:
            self._schedule_save({**self.state_dict(), "timer_deadlines": {}})
        self._closed = True
        self._stop_animation()
        self.leader = None
        self.followers = []
        self._motion_timer.close()
        self._motion_night_timer.close()
        self._occupancy_timer.close()
        if self._heal_selfcheck_handle is not None:
            self._heal_selfcheck_handle.cancel()
            self._heal_selfcheck_handle = None
        if self._light_sync_end_handle is not None:
            self._light_sync_end_handle.cancel()
            self._light_sync_end_handle = None
        if self._lights_off_recheck_handle is not None:
            self._lights_off_recheck_handle.cancel()
            self._lights_off_recheck_handle = None
        self._stop_circadian()
        if self._brightness_step_unsub is not None:
            self._brightness_step_unsub()
            self._brightness_step_unsub = None
            self._brightness_step_listened_ids = []

<p align="center">
  <img src="assets/Home%20Assistant%20Area%20Lighting%20%28128x128%29.png" alt="Area Lighting" width="128" height="128">
</p>

[![GitLab CI](https://gitlab.idleengineers.com/aaron/home-assistant-area-lighting/badges/main/pipeline.svg)](https://gitlab.idleengineers.com/aaron/home-assistant-area-lighting/-/pipelines)
[![HACS Custom](https://img.shields.io/badge/HACS-Custom-41BDF5.svg)](https://hacs.xyz)

# Area Lighting

> The canonical source for this project is [gitlab.idleengineers.com/aaron/home-assistant-area-lighting](https://gitlab.idleengineers.com/aaron/home-assistant-area-lighting).
> The [GitHub repository](https://github.com/aarontc/home-assistant-area-lighting) is a read-only mirror that exists so HACS can install it. Please file issues and merge requests on GitLab.

`area_lighting` is a Home Assistant custom component for managing lights on a per-area basis.
Its purpose is to replace large collections of ad hoc automations, scripts, scenes, helpers, and
device-specific logic with one consistent behavioral model.

> **Configuration reference:** every key in `area_lighting.yaml` is documented in [`CONFIGURATION.md`](CONFIGURATION.md).

## Getting Started

Area Lighting requires Home Assistant 2026.3 or later.

### Installation via HACS

1. Open HACS in your Home Assistant instance.
2. Go to **Integrations** → **⋮** (top-right menu) → **Custom repositories**.
3. Add the repository URL (HACS only supports GitHub, so use the mirror):
   ```
   https://github.com/aarontc/home-assistant-area-lighting
   ```
4. Select **Integration** as the category and click **Add**.
5. Search for **Area Lighting** in HACS and click **Install**.
6. Restart Home Assistant.

### Manual Installation

Copy the `custom_components/area_lighting` directory into your Home Assistant
`config/custom_components/` directory and restart.

The component is event-driven. It reacts to four categories of inputs:

1. Remote control button presses
2. Ambient zone changes driven by time of day, sun position, or future built-in logic
3. Motion and occupancy sensor activity
4. External Home Assistant changes, including dashboards, scenes, and other integrations

The intent is not merely to remember "which scene is active", but to track why the area is in its
current condition so that later events can be handled correctly.

## Status legend

This README now serves two purposes:

1. Describe the intended behavior of the component
2. Mark which parts are already implemented in code and which are still target behavior

Status labels used below:

1. `Implemented` means the current code substantially does this now
2. `Partial` means the code does part of it, but important edge cases or details still differ
3. `Pending` means this is target behavior, not current behavior

## Design goals

The system is designed to:

1. Provide predictable 5-button remote behavior in every area
2. Expose a virtual circadian scene that sets the lights' brightness and color temperature from the sun
3. Support ambient lighting periods, including holiday-aware ambience
4. Support motion-triggered lighting and occupancy-based shutoff
5. Detect when something outside `area_lighting` changed the lights and fall back to `manual`
6. Preserve enough state across restarts to recover timers, ambience ownership, and scene context

## State model

Status: `Implemented`

Each area tracks three orthogonal pieces of state:

1. Primary state
   `off`, `scene`, `circadian`, or `manual`
2. Activation source
   `remote`, `motion`, `ambience`, `occupancy`, `holiday`, `scene activation`, `manual/external`
3. Modifiers
   whether the area is `dimmed`, and which scene should be restored when dimming is cleared

The important distinction is between the visual scene and the ownership of that scene.

Examples:

1. A holiday scene activated by ambience is still considered ambient behavior
2. The same holiday scene activated by the favorite button is user-owned behavior
3. A dimmed daylight scene is still fundamentally "daylight", not `manual`
4. External light changes move the area to `manual` because the component no longer knows the real scene intent

## High-level state machine

Status: `Implemented`

Notes:

1. The current code does implement primary state, source tracking, and dimmed restoration context
2. The exact transitions shown here are the target model, but some edges still differ in code
3. In particular, holiday/ambient fallback nuances and dimming-from-`off` behavior are not fully aligned yet

```mermaid
stateDiagram-v2
    [*] --> Off

    Off --> Circadian: on / default on
    Off --> HolidayScene: on / holiday active and area supports it
    Off --> AmbientLike: off / ambience active
    Off --> Night: favorite / no holiday, night available
    Off --> RestoredDimmed: raise or lower / restore scene, all lights to minimum
    Off --> Manual: external light changes

    AmbientLike --> Off: off
    AmbientLike --> Circadian: on
    AmbientLike --> HolidayScene: favorite / holiday available
    AmbientLike --> Night: favorite / fallback
    AmbientLike --> AmbientLike: raise or lower
    AmbientLike --> Manual: external light changes

    Circadian --> Off: off / no ambience
    Circadian --> AmbientLike: off / ambience active
    Circadian --> DaylightOrEvening: on
    Circadian --> CircadianDimmed: raise or lower
    Circadian --> HolidayScene: favorite / holiday available
    Circadian --> Night: favorite / fallback
    Circadian --> Manual: external light changes outside circadian

    DaylightOrEvening --> Off: off / no ambience
    DaylightOrEvening --> AmbientLike: off / ambience active
    DaylightOrEvening --> DaylightOrEvening: on / toggle daylight <-> evening
    DaylightOrEvening --> SceneDimmed: raise or lower
    DaylightOrEvening --> HolidayScene: favorite / holiday available
    DaylightOrEvening --> Night: favorite / fallback
    DaylightOrEvening --> Manual: external light changes

    Night --> Off: off / no ambience
    Night --> AmbientLike: off / ambience active
    Night --> Evening: on
    Night --> SceneDimmed: raise or lower
    Night --> HolidayScene: favorite / holiday available
    Night --> Night: favorite / fallback
    Night --> Manual: external light changes

    HolidayScene --> Off: off / no ambience
    HolidayScene --> AmbientLike: off / ambience active without holiday fallback
    HolidayScene --> Circadian: on
    HolidayScene --> Night: favorite
    HolidayScene --> SceneDimmed: raise or lower
    HolidayScene --> Manual: external light changes

    Manual --> Circadian: on / default on
    Manual --> HolidayScene: on / holiday active and area supports it
    Manual --> AmbientLike: off / ambience active
    Manual --> HolidayScene: favorite / holiday available
    Manual --> Night: favorite / fallback
    Manual --> Manual: raise or lower
    Manual --> Off: all lights externally off
```

`AmbientLike` means the literal `ambient` scene, a holiday's ambient scene such as `christmas_ambient`,
or a holiday scene in an area that defines no ambient scene for that holiday. `HolidayScene` is the
holiday's own scene, such as `christmas`. See [Holiday scenes](#holiday-scenes).

When a remote has `buttons.favorite` configured, the favorite edges above are
replaced by `<any state> → <configured scene>: favorite / override set`.
The default holiday/night cycling is skipped entirely.

## Event sources

The easiest way to reason about the component is by event family rather than by raw state enum.

### 1. Remote controls

Status: `Implemented`

Each remote has five buttons:

1. `on`
2. `raise`
3. `favorite`
4. `lower`
5. `off`

#### `on`

Status: `Implemented`

`on` is the primary scene-cycling input.

Default behavior:

1. If a global holiday scene is enabled and the area has a matching scene, activate that holiday scene, such as `christmas`, never `christmas_ambient`
2. Otherwise activate the virtual `circadian` scene

After the default scene is active:

1. If the current scene is dimmed, `on` restores that same scene and clears the dimmed flag
2. If the current scene is `circadian`, `on` toggles to a fixed scene based on sun position
3. If the current scene is `daylight`, `on` activates `evening`
4. If the current scene is `evening`, `on` activates `daylight`
5. If the current scene is `night`, `on` activates `evening`
6. If the current scene is a holiday scene, `on` activates `circadian`
7. From `ambient`, a holiday's ambient scene or `manual`, `on` behaves the same as from `off`

The intent is to surface the most appropriate default first, then let repeated `on` presses swap
between useful working and relaxing scenes. `night` and holiday-special behavior are treated as
special-access modes rather than the main cycle.

Current code notes:

1. Default `holiday -> circadian` behavior is implemented
2. Dimmed-scene restoration is implemented
3. `circadian -> daylight/evening`, `daylight <-> evening`, `night -> evening`, and `holiday -> circadian` are implemented
4. The current code also allows `night_mode` to affect default `on` selection more broadly than this README describes

**Per-remote sequence** via `buttons.on`:

A remote can put its own scenes at the start of the cycle. List them under
`buttons.on`, and quote the key, because YAML reads a bare `on` as `true`:

```yaml
lutron_remotes:
  - id: abc123
    name: Entry Remote
    buttons:
      "on": [study]
```

From `off`, `manual`, `ambient`, `night` or any other scene that is neither
listed nor part of the rotation below, `on` activates the holiday scene when
one is active and the area defines it, and otherwise the first listed scene.
From the holiday scene it activates the first listed scene, and each listed
scene leads to the next. After the last one comes the usual rotation:
`circadian`, then the inverted sun position, then `daylight` and `evening`
alternating. Once in that rotation, `on` stays in it. With `[study]`,
Christmas active and daylight lights enabled, presses run `christmas → study
→ circadian → evening → daylight → evening …`.

Night mode does not change the start of the sequence, and neither does a
leader the area follows. A dimmed scene is still restored first, and motion
and other remotes keep the default cycle. Listed slugs must be scenes the area
defines, with no repeats. `off`, `circadian`, `daylight`, `evening` and the
holiday scenes are rejected, because the cycle already places them.

#### `raise`

Status: `Implemented`

`raise` always means "increase brightness without losing scene context".

**Which lights are affected:** `raise` and `lower` only modify lights that are
**currently on**, stepping each by the brightness step. The one exception is a
fully-dark area (no lights on at all): there `raise` and `lower` behave
identically, restoring the remembered scene and turning **that scene's** lights
on at the minimum dimming level (the brightness step) so the room comes up
gently. Lights the scene leaves out stay dark. If the restored scene lights
nothing in this area, every light comes up instead, so dim up never leaves a
dark room dark.

Stepping always addresses individual bulbs, never a `light_clusters` zone
entity. A zone reports itself as on while any one member is lit, and Home
Assistant turns a brightness step aimed at a zone into a single absolute
brightness applied to every member — which would switch the dark members on
and flatten the lit ones to one level. Members of a zone are therefore
stepped one by one, and each keeps its own brightness relative to the others.

A press moves the brightest lit bulb by the step, 12% of full brightness, and
scales every other lit bulb by the same factor. A room with an overhead at 98%
and vanities at 50% goes to 86% and 44% on one lower press, not 86% and 38%,
so all its lights dim together and reach off on the same press. Once the
brightest bulb reaches 100%, further raise presses keep raising the dimmer
ones. A bulb that
reports no brightness, such as an on/off light, still gets a plain 12% step.

A press steps from the level area_lighting last sent a bulb when the bulb has
not yet reported it, for up to 5 seconds and until the next scene activation.
Hue bulbs can take over a second to report, and a quick second press used to
step from the old level and change nothing. Presses run one at a time, so
their commands reach the bulbs in order. A press waits at most 10 seconds for
the one before it, and after that order is not guaranteed.

Behavior:

1. If any lights are on, raise just those lights, the brightest by 12% of full brightness and the rest in proportion; lights that are off stay off
2. If no lights are on, restore the remembered scene (or the default on-scene) for color and next-`on`-press context, then bring that scene's lights up to 12.5% (the minimum) and mark the area `dimmed`. The remembered scene survives the room going dark, so a room that was showing `evening` when it turned off comes back to `evening` rather than to the default on-scene. Turning off from `manual` records nothing to restore
3. From `circadian` (with lights on), disengage circadian control before stepping brightness
4. From scene-based states other than `manual`, mark the area as `dimmed`
5. From `manual`, increase brightness but do not reinterpret the area as a known scene

`raise` does not enter `manual`. A dimmed scene is still a known scene with modified brightness.

Current code notes:

1. Step size defaults to `12` (rounded from `12.5%` because HA's `brightness_step_pct` service field is an int); configurable per area via `brightness_step_pct`. The same step doubles as the minimum dimming level used when lighting a dark area
2. "Currently on" is read from the live light states, not the tracked scene, so a scene whose bulbs were switched off externally is treated as dark

#### `lower`

Status: `Implemented`

`lower` mirrors `raise`.

Behavior:

1. If any lights are on, lower just those lights, the brightest by 12% of full brightness and the rest in proportion; lights that are off stay off. A press that takes the brightest to 0 turns them all off
2. If no lights are on, behave exactly like `raise` from a dark area: restore the scene and bring every area light up to the minimum (12.5%). (Previously `lower` from a dark area was a no-op.)
3. From `circadian` (with lights on), disengage circadian control before stepping brightness
4. From scene-based states other than `manual`, mark the area as `dimmed`
5. From `manual`, decrease brightness but remain in `manual`

Current code notes:

1. Step size defaults to `12` (rounded from `12.5%`, see `raise`)
2. `raise` and `lower` share a single `_adjust_brightness` implementation

#### `favorite`

Status: `Implemented`

`favorite` is the shortcut into special scenes.

**Default behavior** (when `buttons.favorite` is not configured):

1. If a global holiday scene is configured and the area has a matching holiday scene, activate it
2. Otherwise, if the area supports `night`, activate `night`
3. Otherwise do nothing

Repeated favorite presses alternate between holiday and `night` where both are available.

**Per-remote override** via `buttons.favorite`:

Each remote can override the favorite button target using `buttons.favorite`
in the remote config. This accepts a single scene slug, a list of scene slugs
(for cycling), or a Home Assistant scene entity ID:

```yaml
lutron_remotes:
  - id: abc123
    name: Bedside Remote
    buttons:
      favorite: reading              # always activate "reading"

  - id: def456
    name: Entry Remote
    buttons:
      favorite: [reading, night]     # cycle: reading → night → reading

  - id: ghi789
    name: Custom Remote
    buttons:
      favorite: scene.my_custom      # call scene.turn_on on a HA scene entity
```

When an override is set, the default holiday/night cycling is skipped entirely.
Bare slugs are validated against the area's scenes at config time. Scene entity
IDs (`scene.` prefix) are not validated at config time and cannot appear in a
cycle list.

#### `off`

Status: `Implemented`

`off` is context-sensitive.

Behavior:

1. If ambience is active for this area, `off` activates ambience
2. If the area is already in an ambience-owned state, `off` turns lights fully off
3. If ambience is not active, `off` turns lights fully off

Ambience is considered active only when both are true:

1. The area's `ambience_enabled` flag is on
2. The area's ambient zone boolean is on

Holiday nuance:

1. If `off` falls back into ambience from a normal scene, the holiday's ambient scene is chosen when `input_select.ambient_scene` is `holiday`: `christmas_ambient` if the area defines it, otherwise `christmas`
2. If `off` is pressed while in a holiday scene that also plays the ambient role, the fallback is the literal `ambient` scene without holiday logic. An area with `christmas_ambient` treats `christmas` as a normal scene
3. If the area is already in an ambient state, the next `off` turns the lights off
4. If the fallback would be the literal `ambient` scene and the area has none, `off` turns the lights off
5. With `input_select.ambient_scene` at `moody` and a holiday on, ambience lights `<holiday>_moody` where the area has one and nothing elsewhere ([`CONFIGURATION.md`](CONFIGURATION.md#moody-ambience))

[`CONFIGURATION.md`](CONFIGURATION.md#holiday-scenes) lists the off rules in order.

Current code notes:

1. Ambience gating via both area flag and ambient zone is implemented
2. Falling back to ambience from normal scenes is implemented
3. Turning off from already-ambient states is implemented
4. The "holiday scene -> literal ambient" fallback is implemented in `determine_off_action` in `scene_machine.py` (user-owned holiday without its own ambient scene + ambience active → `ambient`)

### Remote flow

Status: `Implemented`

```mermaid
flowchart TD
    A[Remote event] --> B{Button}

    B -->|On| C{Current state dimmed?}
    C -->|Yes| D[Restore current scene and clear dimmed]
    C -->|No| E{Current state}
    E -->|Off or Manual or Ambient| F[Default on: holiday if available, else circadian]
    E -->|Circadian| G[Activate daylight or evening based on sun-position inversion]
    E -->|Daylight| H[Activate evening]
    E -->|Evening| I[Activate daylight]
    E -->|Night| J[Activate evening]
    E -->|Holiday| K[Activate circadian]

    B -->|Favorite| L{Holiday scene available?}
    L -->|Yes| M[Activate holiday scene]
    L -->|No| N{Night scene available?}
    N -->|Yes| O[Activate night scene]
    N -->|No| P[No action]

    B -->|Raise or Lower| Q{Any lights currently on?}
    Q -->|Yes| R["Step only the on lights: brightest +/-12%, the rest in proportion"]
    R --> S{Known scene?}
    S -->|Yes| T[Mark dimmed]
    S -->|No, manual| U[Remain manual]
    Q -->|No| V["Restore scene, bring that scene's lights to minimum, mark dimmed"]

    B -->|Off| X{Ambience active?}
    X -->|No| Y[Turn lights off]
    X -->|Yes| Z{Already ambience-owned?}
    Z -->|Yes| Y
    Z -->|No| AA[Activate ambience]
```

### 2. Ambient zones

Status: `Implemented`

Ambient zones model the idea that some areas should have low-level lighting during certain periods.
Today those zone booleans are driven by existing Home Assistant automations. In the future that logic
may move into this component.

When an area's ambient zone becomes active:

1. Nothing happens unless the area's `ambience_enabled` flag is also on
2. If ambience is enabled and the area is currently `off`, ambience immediately activates
3. If the area is already on, ambience does not take over

When ambience activates:

1. If a global holiday scene is currently selected and the area has a matching holiday scene, activate the holiday's ambient scene: `christmas_ambient` if the area defines it, otherwise `christmas`
2. Otherwise activate the area's literal `ambient` scene, or stay off if the area has none
3. Record that the source of the current lighting state is `ambience`

When ambience deactivates:

1. If the current lighting state was activated by ambience, turn the area off
2. If the current scene merely happens to be `ambient` or a holiday scene of either kind for some other reason, do nothing

This ownership rule matters. A holiday scene triggered by the favorite button should remain on even if
ambience later turns off.

Current code notes:

1. Ambient activation only while the area is `off` is implemented
2. Ambience ownership tracking is implemented through activation source
3. Ambience deactivation only turns lights off when ambience originally activated them, which is implemented
4. The README describes future in-component ambient-zone scheduling logic; that is still pending
5. Holiday mode changes currently have extra side effects outside ambience alone: enabling holiday can turn on currently-off areas that define that holiday's scene, lighting its ambient scene, and disabling holiday can turn off holiday-owned states entered via the holiday-change path

### Ambient flow

Status: `Implemented`

```mermaid
flowchart TD
    A[Ambient zone or area ambience flag changed] --> B{Ambience active?}
    B -->|No| C{Current state owned by ambience?}
    C -->|Yes| D[Turn area off]
    C -->|No| E[Do nothing]

    B -->|Yes| F{Area currently off?}
    F -->|No| E
    F -->|Yes| G{Matching holiday scene available?}
    G -->|Yes| H[Activate holiday's ambient scene with source=ambience]
    G -->|No| J{Area has an ambient scene?}
    J -->|Yes| I[Activate ambient scene with source=ambience]
    J -->|No| K[Stay off]
```

### 3. Motion and occupancy

Status: `Implemented`

Motion and occupancy serve different purposes.

Motion lighting:

1. Motion can turn lights on
2. When motion stops, a shorter timer begins
3. When that timer expires, lights are turned off as if `off` had been pressed, usually with a fade

Occupancy protection:

1. Any time any light in the area is on, an occupancy timer runs
2. Occupancy sensors reset that timer
3. When the timer expires, the area is turned off as if `off` had been pressed
4. This applies even if the area is in `manual`
5. Ambient-owned states are exempt from occupancy shutoff
6. The per-area `switch.<area>_occupancy_timeout_enabled` (default on)
   can suppress the occupancy timer entirely — when off, the timer does
   not start, and any running timer is cancelled without turning off
   the lights. Turning the switch back on re-arms the timer if the area
   is occupied and all occupancy sensors are clear.
7. A scene with `occupancy_timeout: false` is exempt too. Entering it
   cancels a running timer, and the timer does not start while the area
   stays in it. Leaving it for another lit scene arms the timer as usual.

#### Motion activation

Status: `Implemented`

Motion `on` is conceptually the same as pressing remote `on`, with two additions:

1. The activation source is recorded as `motion`
2. A later motion timeout can perform a fade-out path

Motion while an area is already on:

1. If the current state was triggered by motion, new motion resets the motion timer
2. If the current state was not triggered by motion, motion does nothing
3. Exception: if the area is in `ambient` or a holiday's ambient scene and `motion_override_ambient` is true, motion may promote ambience into a normal active scene. From `christmas_ambient` that is `christmas`
4. If `motion_override_ambient` is false, motion is ignored while ambient is active

Night mode changes motion behavior:

1. Motion defaults to `night` instead of holiday-or-circadian
2. Motion and occupancy timers are generally shorter
3. Fade durations are shorter

Current code notes:

1. Motion activation currently reuses the same `on` logic as remote `on`, which is implemented
2. Motion override of ambient is implemented for literal `ambient` and the holiday ambient scenes
3. Motion retrigger behavior is partially implemented through timer cancellation and re-entry into `lighting_on`
4. The current code does not distinguish all target cases exactly by source ownership
5. Night-mode-specific motion defaults are only partially reflected in current code

#### Timeout behavior

Status: `Implemented`

Motion stop:

1. Start the motion-ended timer
2. Future versions may add an intermediate dimming step before shutoff

Motion timer expiry:

1. Treat it like an `off` event with a fade
2. This means the result is either full off or ambience fallback, depending on ambient conditions

A manual change cancels the motion timers. That covers a remote press, a
scene from the app or a dashboard, the scene select, raise or lower, an
`area_lighting.lighting_*` service call, and a light adjusted by hand. The
occupancy timer keeps running, so the area still turns off once the room
empties. Without occupancy sensors, an area someone has taken over stays on
until someone turns it off. Motion, ambience, holiday, leader and linked
activations leave the motion timers alone.

Occupancy cleared:

1. Start the occupancy timer

Occupancy timer expiry:

1. Treat it like an `off` event
2. This still applies in `manual`
3. This does not apply to ambient-owned states

Current code notes:

1. Motion-off and occupancy timers exist and both route into off/fade behavior
2. Ambient-like states are exempt from occupancy timeout in current code
3. Occupancy timeout still applies to `manual`, which is implemented
4. The broader target story around shorter night-mode timers and smarter dim-before-off behavior is still pending

### Motion and occupancy flow

Status: `Implemented`

```mermaid
flowchart TD
    A[Motion or occupancy event] --> B{Event type}

    B -->|Motion detected| C{Area off?}
    C -->|Yes| D[Apply on logic with source=motion]
    C -->|No| E{Area was motion-triggered?}
    E -->|Yes| F[Reset motion timer]
    E -->|No| G{Ambient and override enabled?}
    G -->|Yes| D
    G -->|No| H[Do nothing]

    B -->|Motion cleared| I[Start motion-ended timer]
    I --> J[Timer expires]
    J --> K[Apply off logic with fade]

    B -->|Occupancy detected| L[Reset occupancy timer]
    B -->|Occupancy cleared| M[Start occupancy timer]
    M --> N[Timer expires]
    N --> O{Ambient-owned?}
    O -->|Yes| H
    O -->|No| P[Apply off logic]
```

### 4. External Home Assistant changes

Status: `Implemented`

`area_lighting` must coexist with the rest of Home Assistant, including dashboards, scripts, scenes,
and integrations that may directly manipulate lights.

#### Known scene activations

Status: `Implemented`

If a Home Assistant scene entity belonging to an area is activated from any source:

1. Track that scene as the area's current scene
2. Preserve enough context for later dimmed-scene restoration
3. Do not treat that scene as part of the normal `on` cycle unless it already belongs there

In other words, scene tracking is broader than button-cycle membership.

#### Manual light changes

Status: `Implemented`

If one or more individual lights are changed outside `area_lighting`, the area enters `manual`.
The exception is an area in `circadian`, described below.

Manual changes include visible attribute changes such as:

1. Brightness
2. Color temperature
3. Other color attributes

This detection should use a hysteresis threshold so tiny changes or immediate writebacks do not
incorrectly force `manual`.

A light in xy color mode matches its target within 0.025 in xy. When the Hue bridge reports the
bulb's gamut, the target clamped to that gamut matches too, so hs `[120, 100]` green matches a
gamut C bulb's green corner, (0.17, 0.70). Other lights compare against the target alone.

Current code notes:

1. External per-light changes can move the area into `manual`, which is implemented
2. The current heuristic is still simple and incomplete
3. A real scene-change grace period is not implemented yet
4. While the area is in `circadian`, manual detection is skipped. A change to a light goes
   undetected, and the next circadian update overwrites it. The one exception is a bulb shed for
   demand response: turning it back on by hand latches the area `manual`. The skip dates from before
   area_lighting sent the circadian updates itself. Now that it does, it could tell its own updates
   from a user's. Section 7 of the
   [design spec](docs/superpowers/specs/2026-10-10-internalize-circadian-design.md#7-manual-change-detection-during-circadian)
   records what that would take.

#### Light sync

Status: `Implemented`

A Hue Play HDMI Sync Box, or any app that streams to a Hue entertainment area,
drives the lights itself. Its changes would latch the area `manual`. List the
entities that are on while that happens in the area's `light_sync_entity_ids`.
The Hue integration's entertainment area sensor is one:

```yaml
- id: media_room
  light_sync_entity_ids:
    - binary_sensor.media_room_tv_entertainment_configuration
```

While any of them is on, manual detection, scene self-healing and the
all-lights-off check skip the area's lights. A Hue bulb that its bridge reports
as streaming is skipped too, whatever the entities say. That covers a bulb
whose report arrives before the entertainment area sensor turns on, and a
sensor that goes `unavailable` mid-stream.

When the last entity stops being `on`, the Hue bridge puts the lights back as
they were before the stream. Four seconds later the area re-applies its scene
or circadian, the way a demand response change does, and a kelvin route is
worked out again from scratch. A scene picked during the stream therefore takes
effect when the stream ends. The four seconds start again while an alert runs
in the area, and while any of its Hue bulbs still reports streaming unless an
entity reads `off`. An area that is off, `manual` or
dimmed then is not re-applied, and a `manual` or dimmed one whose lights the
restore left dark turns off.

Animations and circadian updates keep sending during the stream. The stream
overrides them, and the re-apply sets the lights right afterwards.

#### Scene self-healing

Status: `Implemented`

Not every out-of-band divergence is a genuine manual change. Power-on defaults
from a Philips Hue bridge, RF dropout recoveries, or a bulb returning from
`unavailable` can land the bulb at a value it was never commanded to. The
component classifies each divergence into one of three buckets:

1. **Still settling** (mid-fade) — ignored, as before.
2. **Glitch** — either the bulb's previous state was `unavailable`/`unknown`
   (recovery), or the divergence occurred within the heal window
   (`transition + 4 s grace + 60 s`) of the scene command — the component
   instantly re-asserts only that bulb's scene target. The area state is not
   changed; it stays in its active scene.
3. **Manual change** — divergence outside the heal window on a reachable
   bulb — latches `manual`, as before.

A one-shot post-settle self-check is scheduled at scene activation to catch
a glitch that lands *during* a fade (which the event path ignores as still
settling).

Self-healing stands down entirely in three situations, because in all three the
lights are meant to differ from the scene:

- **While an alert pattern is running.** The alert owns the area's lights and
  restores them itself when it finishes. This includes a self-check armed by a
  scene that activated part-way through the pattern.
- **While the area is `dimmed`.** A dimmed area sits below its scene targets by
  definition, so healing it would simply undo the dim.
- **During a light sync** (see above), and for the four seconds after it ends.

A stood-down heal does not count against the 3-heals-in-5-minutes budget
below.

If a bulb is healed more than 3 times within 5 minutes, the component gives
up on it: it stops healing, latches `manual`, and raises a Home Assistant
Repairs issue (`scene_drift_unhealable`) naming the area and bulb. The issue
is cleared automatically the next time the area activates a scene or all of
its lights are turned off.

The feature is on by default. Set `scene_self_heal: false` at the top level
of `area_lighting.yaml` to disable it globally (divergence always latches
`manual`, no self-check, no Repairs issue).

#### All lights externally turned off

Status: `Implemented`

If all lights in an area become off:

1. The area state becomes `off`
2. Motion and occupancy timers are canceled
3. Dimmed restore information is cleared

A light the current scene turned on counts as on until its fade and the
4-second report grace have passed. A scene that swaps one set of lights for
another can report the old lights off before the new ones report on, and the
area is not really dark then. If every light still reads off at that point,
the area turns off.

Only a light going from on to off turns the area off at once. When the report
that leaves every light off comes from a light that was not on before, such as
one back from `unavailable`, the area checks again 5 minutes later. A
`switch_as_x` light reads off after a restart until its switch first reports.

Current code notes:

1. Transitioning to `off` and clearing dimmed context is implemented
2. Circadian adjustment stops when all lights go off
3. Motion, motion-night, and occupancy timers are cancelled (`controller.py:1271-1273`)

### 5. Alerts

Status: `Implemented`

Alert mode flashes lights in one or all areas according to a named
pattern, then restores their previous state. Patterns are defined
globally under `alert_patterns` in the area_lighting YAML config and
triggered via the `area_lighting.alert` service.

During an alert:

1. All light states in the area are captured for later restore
2. Manual detection, lights-off detection, and occupancy light tracking
   are suppressed (light changes from the alert are not interpreted as
   user overrides or scene transitions)
3. Motion, motion-night, and occupancy timers are paused — if a timer
   would have fired during the alert, it fires immediately after the
   alert completes (against the restored light state)
4. After the pattern finishes, lights are restored to their pre-alert
   state (if `restore: true`, which is the default)

A manual action stops an alert in progress: a remote press, a scene from the
app, the scene select, raise or lower, or an `area_lighting.lighting_*`
service call. The alert sends nothing more and restores nothing, so the
lights and scene are whatever that action set. Timers the action left alone
resume. The `area_lighting.alert` call that started the alert returns
normally. A light adjusted by hand during an alert does not stop it, since
its report cannot be told apart from the alert's own flashes.

Alerts are orthogonal to the scene state machine — they do not cause
scene transitions and have no lasting effect on the area's state.

#### Alert patterns

Each pattern defines a list of steps executed in order. Steps specify
which lights to target (`all`, `color`, or `white`), what state to set,
and how long to hold before the next step. The full step sequence can
repeat, and `start_inverted` ensures a strobe pattern always begins
with a visible contrast regardless of the lights' current state.

The `color` and `white` targets are resolved at runtime from each
light's `supported_color_modes` attribute — no per-light capability
flags need to be configured.

Example configuration with both a color flash and a strobe pattern:

```yaml
area_lighting:
  alert_patterns:
    blue_alert:
      steps:
        - target: color
          state: "on"
          brightness: 255
          rgb_color: [0, 0, 255]
        - target: white
          state: "off"
      delay: 3.0
      restore: true

    three_flashes:
      steps:
        - target: all
          state: "on"
          brightness: 255
          delay: 1.0
        - target: all
          state: "off"
          delay: 1.0
      repeat: 3
      start_inverted: true
      restore: true

  areas:
    # ... area definitions ...
```

**`blue_alert`** — in an area with both color-capable Hue bulbs and
white-only Hue bulbs: captures light states, turns off white-only
lights, sets all color bulbs to maximum-brightness blue, holds for
3 seconds, then restores every light to its prior state.

**`three_flashes`** — in an area with Lutron dimmers (no color): turns
all lights on at full brightness for 1 second, off for 1 second,
repeated 3 times. `start_inverted` means that if all lights are already
on, the sequence starts with an off step instead so the first transition
is always visible. After the flashes, lights are restored.

#### Alert service calls

Trigger an alert from an automation, script, or Developer Tools:

```yaml
# Flash the kitchen with the blue alert pattern
service: area_lighting.alert
data:
  area_id: kitchen
  pattern: blue_alert
```

```yaml
# Flash the living room with three strobe flashes
service: area_lighting.alert
data:
  area_id: living_room
  pattern: three_flashes
```

```yaml
# Flash every area at once (e.g., doorbell notification)
service: area_lighting.alert
data:
  area_id: all
  pattern: blue_alert
```

#### Pattern field reference

| Field            | Type         | Default | Description |
| ---------------- | ------------ | ------- | ----------- |
| `steps`          | list         | required | Ordered list of steps executed per cycle |
| `delay`          | float (sec)  | `0`     | Hold after all steps complete (for non-repeating patterns) |
| `repeat`         | int          | `1`     | Number of times to execute the full step sequence |
| `start_inverted` | bool         | `false` | Reverse step order on the first cycle when the majority of targeted lights already match the first step's state |
| `restore`        | bool         | `true`  | Capture light states before the alert and restore after |

#### Step field reference

| Field              | Type         | Default | Description |
| ------------------ | ------------ | ------- | ----------- |
| `target`           | string       | required | `all`, `color`, or `white` |
| `state`            | string       | required | `on` or `off` |
| `delay`            | float (sec)  | `0`     | Hold after this step before the next |
| `brightness`       | int (0-255)  | —       | Optional brightness for `turn_on` |
| `rgb_color`        | [R, G, B]   | —       | Optional; requires color-capable target |
| `color_temp_kelvin`| int          | —       | Optional |
| `hs_color`         | [H, S]      | —       | Optional |
| `xy_color`         | [X, Y]      | —       | Optional |
| `transition`       | float (sec)  | —       | HA transition for the light call |

## State ownership and precedence

Status: `Implemented`

When multiple things could explain the current area condition, use this precedence order:

1. External light changes -> `manual`
2. Internal remote actions
3. Internal motion actions
4. Internal ambience actions
5. Internal occupancy actions

This means:

1. A remote press after motion-triggered lighting promotes the area into normal user-driven behavior
2. Manual external changes always break the component's certainty about the current scene
3. Occupancy shutoff is intentionally low-priority but still allowed to turn off `manual` states later

Current code notes:

1. The component effectively follows most of this precedence model
2. Some precedence is implicit in event handlers rather than centralized as a formal conflict-resolution system

## Persistence and restart behavior

Status: `Implemented`

The component should persist enough state to recover area behavior across Home Assistant restarts.

At minimum, persist:

1. Current primary state
2. Current scene slug
3. Activation source
4. Dimmed flag and previous scene
5. Area toggles such as ambience enabled, motion enabled, override ambient, night mode
6. Timer-related information needed to reconstruct pending shutoff behavior

After restart, the component should:

1. Restore known area state as accurately as possible
2. Re-evaluate whether ambience should now be active or inactive
3. Handle timers that would have expired while Home Assistant was offline
4. Continue treating ambience-owned scenes differently from user-owned scenes

Current code notes:

1. Core area state and all toggles are persisted (including occupancy
   timeout enabled)
2. Timer deadlines are persisted and restored across restarts — past-due
   timers fire immediately on startup
3. On startup, if persisted state is OFF but any physical light is on,
   the area transitions to MANUAL so tracked state matches reality
4. On startup, an area whose persisted scene the config no longer has
   transitions to MANUAL and its lights are left as they are
5. Manual detection starts once Home Assistant has started and the area has
   rebuilt its scene's targets. A light changed by hand before then does not
   latch `manual`
5. Replaying or reconciling events that occurred while Home Assistant was offline is still pending

## Reload

Status: `Implemented`

`area_lighting.reload` re-reads the YAML and applies it to the running areas
without a restart. It validates the new config first. If validation fails,
the service call raises the error and nothing changes.

| Change | Result |
|---|---|
| Lights, circadian groups, kelvin routes, sensors, remotes, `scene_self_heal` | Applied to the running area. Its scene, dimmed flag and timer deadlines are kept. |
| Global `circadian:` block | Areas in circadian pick up the new values at the next update. |
| Scene added or removed | Its scene entity is added or removed, and the `last_scene` select's options follow. An area showing a removed scene switches to `manual` and leaves its lights as they are. |
| Scene contents | Used at the next activation. An area already in that scene compares manual changes against the new contents at once. |
| Area name | Friendly names change. Entity ids do not, because they come from the area id. |
| Area added | A new controller and entities, with the state it had if the id was used before. |
| Area removed or `enabled: false` | Its entities become unavailable but keep their registry entries, so adding the area back keeps your entity customizations. Its state is saved without timers. |
| Area id changed | One removal and one addition. |

Areas that survive a reload keep their entities, and
`select.<area>_last_scene` keeps its value unless its scene was removed, so a state trigger with `to:` on
it does not fire. Adding or removing a scene changes the select's `options`
attribute, and renaming the area changes its friendly name. Either one fires
a state trigger on the select that has no `to:`, `from:` or `attribute:`.
A motion or occupancy countdown stops when the area loses those sensors, or
when a newly configured sensor is already on. A reload turns no lights on
for a sensor that is on.

## Rules summary

Status: `Implemented`

The shortest useful summary of the intended behavior is:

1. Remote `on` chooses the best default scene first, then cycles between useful active scenes
2. `favorite` is for special modes like holiday and `night`
3. `raise` and `lower` adjust brightness without losing scene identity
4. Ambient behavior depends on ownership, not just the visible scene name
5. Motion behaves like `on`, but with timeout ownership and fade-out handling
6. Occupancy is a long-running safety net and still applies to `manual`
7. External light changes break scene certainty and move the area to `manual`
8. Persistence matters because restart recovery changes later off/ambient decisions

## Configuration concepts

An area configuration generally needs to define:

1. The area identity and light group
2. The scene slugs available for that area
3. The lights and their circadian groups
4. Optional holiday scenes, with optional separate ambient scenes such as `christmas_ambient`
5. Optional ambient scene and ambient zone membership
6. Optional motion and occupancy sensors
7. Optional remote devices and their additional actions
8. Optional timer durations (normal and night-mode overrides)
9. Optional `brightness_step_pct` per-area override (default 12)
10. Optional `night_fadeout_seconds` per-area override
11. Optional global `alert_patterns` defining named flash/strobe effects
12. Optional `circadian_kelvin_routes` for fixtures mixing lights at different native color temperatures — while the `circadian` scene is active, dispatches a configured set of lights between mutually-exclusive routes based on the live target kelvin (see [`CONFIGURATION.md`](CONFIGURATION.md))

This README intentionally describes behavior first. The exact YAML or storage format can evolve as long
as these behavioral guarantees remain true.

## Fade times

Scene activations and the off actions send these transitions, fractions
included. Alert restores, scene heals and demand-response shedding send none.

| What | Fade |
| --- | --- |
| Any scene other than off and circadian, activated with no transition from a remote, motion, the app or anywhere else | 0.5 seconds |
| Entering circadian, a light turned on mid-circadian, a sleep change | 0.5 seconds |
| Remote off, the off scene, and every other off that names no transition (force-off, ambience, holiday, leader, linked cleanup) | `number.<area>_manual_fadeout_seconds`, default 1.5 |
| Motion and occupancy timer expiry | `number.<area>_motion_fadeout_seconds`, default 60, or `night_fadeout_seconds` in night mode |
| `scene.turn_on` with `transition:` | that value, except on the off and circadian scenes, which ignore it |

For example, `scene.turn_on` on `scene.den_evening` with no transition fades
the den in over 0.5 seconds, and a Pico off fades it out over 1.5.

Home Assistant's Z-Wave JS light integration cuts a transition to whole
seconds before sending it, so a Z-Wave light switches 0.5-second fades
instantly and fades 1.5-second ones over 1. Hue, WLED and MQTT lights keep the
fraction.

## Entity visibility

Each area gets its scenes, five switches, six timeout and fadeout numbers, a
`last_scene` select and an `occupied` binary sensor. All of them register
hidden, as do `sensor.area_lighting_diagnostics` and
`sensor.area_lighting_circadian`, so the dashboards Home
Assistant generates by itself (the default Overview, the legacy Overview and
the Areas dashboard) leave them out. The three global master switches below
and `number.area_lighting_circadian_min_brightness_reduction` stay visible. Hidden entities still work in automations, scripts, remotes and
any card you add by hand, and they still appear on the area's page under
Settings → Areas.

To show one, open it from Settings → Devices & services → Entities, click the
gear icon, turn on **Visible** and click **Update**. To show several at once,
select them in that table and choose **Unhide selected**.

Home Assistant treats hidden entities differently in two other places. An
action aimed at an area, device or label skips them, so `switch.turn_off`
targeting the Kitchen area leaves `switch.kitchen_motion_light_enabled` alone.
Home Assistant does not expose a newly registered hidden entity to voice
assistants. An entity it already exposed keeps its current setting.

Home Assistant applies the hidden default only when it first registers an
entity. So that existing installs match, the first start after upgrading
hides every entity an earlier release registered, except the global master
switches and the minimum brightness reduction. It runs once, so an entity you un-hide later stays visible.

## Global master switches

The integration creates three global master switches of its own — no helpers
required. The motion and occupancy switches default to on, the
demand-response switch defaults to off, and all three survive restarts:

| Entity | Purpose |
|---|---|
| `switch.area_lighting_motion_lights_enabled` | Master switch for motion turning lights on |
| `switch.area_lighting_occupancy_timeout_enabled` | Master switch for the occupancy timer turning lights off |
| `switch.area_lighting_demand_response_active` | Master switch for demand-response load shedding |

The motion and occupancy switches are each ANDed with the matching per-area
switch (`switch.<area>_motion_light_enabled` /
`switch.<area>_occupancy_timeout_enabled`): a feature runs in an area only
when both the global switch and that area's switch are on.

Migration note: these replace the external
`input_boolean.motion_light_enabled` helper, which is no longer consulted
and can be deleted. Automations or dashboards that toggled the old helper
must target `switch.area_lighting_motion_lights_enabled` instead. On
upgrade, motion lighting is re-enabled by default because the owned switch
defaults to on.

## Circadian lighting

Status: `Implemented`

`circadian` is a virtual scene with no fixed light states. While an area is
in it, area_lighting sets the brightness and color temperature of the area's
grouped lights from the position of the sun, and keeps updating them. It
needs no other integration. Keys and defaults are in
[`CONFIGURATION.md`](CONFIGURATION.md) under "Circadian" and
"`circadian_groups`".

**The curve.** A percent runs from -100 at solar midnight through 0 at
sunrise and sunset to +100 at solar noon. Sun times come from Home
Assistant's location and elevation. By day the color temperature rises with
the percent from `min_colortemp` to `max_colortemp`, and at night it stays at
`min_colortemp`. `sensor.area_lighting_circadian` reports the percent as its
state and the color temperature in kelvin as its `colortemp` attribute. Like
the per-area entities, it is hidden by default.
It exists as soon as the integration loads, so automations can trigger on
it at startup.

**Groups and types.** A light follows the curve when it names a
`circadian_group` declared in its area and a `circadian_type`. The group
sets the brightness bounds: `max_brightness` from sunrise to sunset, then
down towards `min_brightness` at solar midnight and back up by sunrise. The
type decides what is sent: `ct` sends brightness and `color_temp_kelvin`,
`rgb` sends brightness and `rgb_color`, and `brightness` sends brightness
only. Lights without a group are left as they are.

**Sleep.** A group with a `sleep_entity` uses `sleep_brightness` and
`sleep_colortemp` instead of the curve while that entity's state is one of
`sleep_state`, for example dim, warm stairs while the theater is in `movie`.
A missing entity counts as awake. When the entity's state changes, the
group's lights that are on get the new values with a half-second transition.

**Minimum brightness reduction.**
`number.area_lighting_circadian_min_brightness_reduction` lowers every
group's `min_brightness` by a percentage of itself, from 0 (the default) to
100 in steps of 5. At 50, a group with `min_brightness: 40` bottoms out at
20% at solar midnight. The curve still starts from `max_brightness` at
sunset, so the reduction dims the evening more and more as it goes on and
leaves the day alone. It does not change `sleep_brightness`. A new value
reaches the lights that are on at once, fading over `transition` seconds.
The value survives restarts and stays until someone changes it. Unlike the
per-area entities, it is visible, so it can go on a dashboard.

**Updates.** Entering circadian sends every grouped light outside a kelvin
route the current values with a half-second transition, which also turns on
the ones that were off. After that, every `interval` seconds (default 300)
the grouped lights that are on get the current values, fading over
`transition` seconds (default 60). Lights that are off stay off. A grouped
light that comes on (from off, `unavailable` or `unknown`) gets the current
values with a half-second transition. A brightness percentage `b` is sent as
`brightness: round(b * 2.55)`, between 1 and 255.

**Leaving circadian.** Updates stop when the area leaves `circadian` for
any reason: another scene, off, raise or lower, all lights turning off, a
manual change, or choosing another scene in `select.<area>_last_scene`.
Choosing `circadian` in that select starts them again, and the lights follow
at the next update.

**Routes.** In an area with `circadian_kelvin_routes`, the route follows the
circadian color temperature at each update. A route light with a group turns
on with its group's values, and a route light without a group is only
switched on and off.

**Demand response and alerts.** Updates skip bulbs shed for demand response,
and skip `light_clusters` entities while demand response is active. While an
alert owns an area, the area gets no updates. When the alert ends, the
area's lights that are on get the current values, including a sleep change
made during the alert.

**Restarts.** An area that was in `circadian` when Home Assistant stopped
resumes at startup. Its lights that are on get the current values with the
configured `transition`, and lights that are off stay off.

**Inside other scenes.** A scene stanza of `circadian: true` keeps that light
on the curve while the area is in the scene, and the scene's other lights
keep their static targets. Such a light gets the same values and updates as
in `circadian`, and leaves them on the same events. The stanza may set
`min_brightness` and `max_brightness` for that scene in place of the group's.
Kelvin routes do not
apply inside such a scene, and the light never animates. `snapshot_scene`
refuses a scene with circadian lights. The diagnostics sensor lists the
lights on the curve in `per_area.<area>.circadian_lights`. Rules and
validation are in [`CONFIGURATION.md`](CONFIGURATION.md#circadian-lights-in-a-scene).

## Holiday scenes

Status: `Implemented`

`input_select.holiday_mode` picks the active holiday. An area that defines
the matching scene, such as `christmas`, uses it. One that does not treats
the holiday as `none`.

A holiday scene does two jobs: ambience while the zone's ambient lighting is
on, and the scene people get from motion, `on` and favorite. An area can split
them by also defining `<holiday>_ambient`, such as `christmas_ambient`.
Ambience, holiday-mode changes and off then use `christmas_ambient`, and
`christmas` becomes an ordinary scene for people, usually with some lights
on the circadian curve. A split `christmas` arms the occupancy timer and
`christmas_ambient` does not. Motion in `christmas_ambient` steps up to
`christmas` when `motion_override_ambient` is on. An area without
`christmas_ambient` uses `christmas` for both jobs, as before.
[`CONFIGURATION.md`](CONFIGURATION.md#holiday-scenes) has the table of which
scene each path lights, the off rules and the limits.

## Animated scenes

Declare named `animations` at the top level, then list their names on a
scene with an `entities` map. Animated lights rotate through the palette on
each period. Areas running the same animation use the same clock step,
including areas that join halfway through a period.

```yaml
area_lighting:
  animations:
    christmas_drift:
      period: 60
      transition: 60
      palette:
        - hs_color: [0, 100]
          weight: 2
        - hs_color: [128, 100]
          weight: 2
        - color_temp_kelvin: 5000
          brightness: 120
    party:
      period: 2
      transition: 0.5
      palette:
        - hs_color: [0, 100]
        - hs_color: [120, 100]
        - hs_color: [240, 100]
  areas:
    - id: kitchen
      name: Kitchen
      lights:
        - id: light.kitchen_overhead
          roles: [color, dimming]
        - id: light.kitchen_sink
          roles: [white, dimming]
        - id: light.kitchen_island
          roles: [color, dimming]
      scenes:
        - id: christmas
          name: Christmas
          animations: [christmas_drift, party]
          entities:
            light.kitchen_overhead:
              state: "on"
              brightness: 255
              hs_color: [0, 100]
            light.kitchen_sink:
              state: "on"
              brightness: 200
              color_temp_kelvin: 2700
            light.kitchen_island:
              state: "on"
              brightness: 255
              hs_color: [0, 100]
              animate: false
```

`select.area_lighting_christmas_animation` chooses the animation for every
area's `christmas` scene. It starts with `christmas_drift` in this example.
Choose `off` to restore static scene colors. An area whose scene does not
list the selected animation also uses its static scene. The choice survives
restarts. After a reload removes that choice, it returns to the first
configured animation.
Only enabled areas contribute the select's name, choices and default.
Changing the selection leaves an area alone when its effective animation
stays the same.

Only on lights whose scene stanza sets `hs_color`, `rgb_color`,
`rgbw_color`, `rgbww_color` or `xy_color` animate. Color-temperature lights,
dimmers and off lights keep their scene targets. `animate: false` keeps a
colored light static. Snapshots preserve white lights by their recorded
color mode. While an animation is selected, activations also skip cluster
entities so their static colors cannot override the individual bulbs.

Lights follow their order in `entities`. Each step moves every animated
light forward one palette slot. `weight` repeats an entry's slots, with
interleaving to spread repeated colors across the lights. A palette entry
can replace brightness; otherwise each light keeps its scene brightness.
`period` must be at least one second. `transition` defaults to the period
and may be any duration from zero to the period.
Activating the scene keeps the caller's transition, or 0.5 seconds by
default. Only animation steps, selection changes and reloads use the
animation's transition. A slow activation catches up as soon as it finishes
if it missed the next step. Setting the area's last-scene select also
starts animation steps.

Alerts and dimming pause the animation. It resumes when the alert ends or
`lighting_on` clears dimming. Leaving the scene, turning the area off or a
manual light change stops it. Demand response keeps shed bulbs off during
every step. Reloading a running scene applies the updated animation.
`circadian: true` lights never animate.
`snapshot_scene` refuses scenes with animations, even with the select off,
because a snapshot would capture only one step. Existing snapshots still
receive the animation overlay.
After the first tick, changes outside the animation's accepted color path
and brightness range stop it, including just after a command and with
scene self-heal enabled. The four-second grace after scene activation still
covers staged turn-on reports, even when the first tick has already run. Reports along
the current fade's color path are accepted within its brightness range.
For four seconds after each tick, late reports along the previous fade's
path and brightness range also count. This includes colors clamped to Hue
bulb gamuts. Hue fades to or from white follow curved color paths, so when
either endpoint uses color temperature or has saturation below 90, any
color is accepted while the light is on and its brightness is in range.
This lasts for the transition plus four seconds after the tick, or only
four seconds for the previous fade. A person's color-only change during a
fade to or from white usually goes unnoticed, and the next step overwrites
it instead of latching `manual`. Brightness outside the range and turning a
light off still stop the animation. Turning every light off puts the area
in `off` without waiting for the fade. The area's own turn-off keeps the last tick's transition
window, so a late echo never latches `manual`.
A light recovering from unavailable or unknown never latches `manual`.
With self-heal enabled it heals; otherwise the next tick recolors it.

A failed light command is logged and the animation keeps ticking. A failure
in one area during reload or startup does not prevent later areas from
resuming their animations or circadian lighting.

Lights without transition support jump between colors. Fast animations suit
a room or two: a Hue bridge accepts roughly ten light commands per second,
so a two-second period over 45 bulbs on one bridge falls behind. A step
that arrives while the previous step is still sending is skipped. Areas
agree on the step, but their radios determine when each bulb receives it.
The area's diagnostics report the running animation's name and step.

See [`CONFIGURATION.md`](CONFIGURATION.md#animation) for the full key reference.

## Demand response

When `switch.area_lighting_demand_response_active` is on (default off, persisted),
each area sheds a fraction of the bulbs any activation would turn on, reducing
load during a utility demand-response event:

- Up to 5 on-bulbs: shed 50%. 6 or more: shed 80%. At least one bulb always
  survives (`keep = ceil(n * (1 - ratio))`), where `n` is how many bulbs that
  specific activation would light.
- Bulbs are shed from the config-order tail of the on-set, so the first-declared
  lights in each area survive. Order your `lights` most-important-first.
- Off commands, alerts, and areas in `manual` are never affected. Flipping the
  switch re-drives each already-lit non-manual area through its normal
  activation path: the shed tail goes off immediately, and clearing the switch
  replays the scene so the shed bulbs return. A flip that lands mid-alert, or
  just before an alert takes over the area, is applied right after the alert
  restores its captured states. Each area is re-driven with its own scene: a
  leader's re-drive does not push its scene onto followers. Demand response
  never blocks normal light control: there is no shared lock, and a flip is
  just another activation. Because the flip re-fires the active scene, a
  manual dim level set before the event returns to scene brightness.
  Manually relighting a shed bulb latches the area `manual` (detected even
  while the area is dimmed or in circadian mode), so a later flip leaves the
  user's override alone.
- While shedding, `light_clusters` entities (Hue Zones) are never driven on
  in any path: they are ignored as direct scene targets, skipped by circadian
  activation and updates (even when a cluster has a `circadian_group`), excluded
  from brightness raise / lower stepping, and a kelvin route whose light is a
  cluster entity is expanded to its member bulbs. The individual members are
  driven instead, so a zone command cannot relight shed bulbs. Kept members
  still coalesce into a single zone command when every member of that zone is
  kept, and without demand response clusters batch exactly as before. A
  stable route reconcile (same route, same shed set) still corrects a member
  whose physical state drifted, without relighting shed members; only
  clusters actually named as route lights join that member convergence, so a
  directly-routed light that merely belongs to an unrelated cluster keeps
  its manual state on stable reconciles.
- With `circadian_kelvin_routes`, circadian shedding counts only the currently
  active route's lights (plus circadian lights outside any route), selected
  with the same hysteresis the router uses, and is
  recomputed when the route changes, so a route swap re-sheds correctly. A
  recompute only re-drives lights whose shed status actually changed, and
  every path that leaves circadian (scene changes, off fades, manual changes,
  the area's scene select entity) or suspends it (dimming) stops route
  reconciliation along with the circadian updates, so the outgoing
  circadian setup never fights the next state.
- Raise / lower from a fully-dark area converges to the all-lights shed: the
  kept bulbs come up at the minimum step and the shed tail is turned off,
  even when the restored scene had lit one of the shed bulbs. Scenes with
  `group_exclude` size the shed over the exclude-filtered on-set and leave
  excluded lights untouched.

Drive the switch from any utility integration or automation with
`switch.turn_on` / `switch.turn_off`.

## Required external entities

`area_lighting` does not create any of these — they must exist in your Home
Assistant instance before the integration loads. The integration creates its
own entities (the global master switches, `sensor.area_lighting_diagnostics`,
`sensor.area_lighting_circadian` and each area's scenes, switches, numbers,
select and binary sensor). On startup, the integration
logs a single error listing any that are missing; it then continues to load
in degraded mode (circadian cycling may behave oddly if globals are missing,
holiday detection is disabled, etc.).

### Global

| Entity | Type | Purpose | Required values |
|---|---|---|---|
| `input_select.holiday_mode` | input_select | Active holiday | `none`, `christmas`, `halloween` |
| `input_select.ambient_scene` | input_select | Ambient flavor toggle | `ambient`, `holiday`, `moody` |
| `input_boolean.lighting_circadian_daylight_lights_enabled` | input_boolean | Sun-position proxy used by `circadian` cycling | on / off |

### Per ambient zone

For every distinct value of `ambient_lighting_zone` referenced by any enabled area:

| Entity | Type | Purpose |
|---|---|---|
| `input_boolean.lighting_{zone}_ambient` | input_boolean | Ambient zone toggle (e.g., `input_boolean.lighting_upstairs_ambient`) |

### Per area

| Entity | Type | Purpose |
|---|---|---|
| Every light with a `circadian_group` | light | Reported as missing if it does not exist, since it would get no circadian updates |
| `light.{area_id}_lights` (optional) | light group | If present, used for fast all-off detection. If absent, the integration aggregates the area's individual lights instead. |

### Required integrations

| Integration | Source | Why |
|---|---|---|
| `lutron_caseta` | HA core | Provides `lutron_caseta_button_event` (only if Pico remotes are used) |

### Example bootstrap

```yaml
input_select:
  holiday_mode:
    name: Holiday Mode
    options: [none, christmas, halloween]
    initial: none
    icon: mdi:party-popper
  ambient_scene:
    name: Ambient Scene
    options: [ambient, holiday, moody]
    initial: ambient

input_boolean:
  lighting_circadian_daylight_lights_enabled:
    name: Circadian Daylight Lights Enabled
  lighting_upstairs_ambient:
    name: Upstairs Ambient Zone
  lighting_downstairs_ambient:
    name: Downstairs Ambient Zone
```

## Stretch goals

Items not in scope for the current implementation but tracked for future
work:

1. **Role-based dimming targets.** `raise`/`lower` currently dims every
   light that's on in the area. A future version should honor a `dimming`
   role on `LightConfig` so a TV-room raise leaves the accent lights
   alone. Role-based targeting for dimming was present in earlier versions
   and was removed in favor of "lights currently on" as the simpler
   baseline.
2. ~~**Follow-area scene mirroring.**~~ **Implemented** as leader/follower
   relationships via `leader_area_id` and `follow_leader_deactivation`
   per-area config. A follower mirrors its leader's scene transitions. A
   follower that would follow its leader into `ambient` but has no `ambient`
   scene turns off instead.
3. **Light followers.** Configurable leader/follower light pairs for
   situations like "fan light tracks ceiling light." Removed pending a
   clearer use case.
4. **Standalone scene-YAML conversion script.** A helper (in `scripts/`,
   not inside the component) that reads templater-generated
   `scenes/templater/*.yaml` files and produces an `area_lighting`
   configuration block, so existing deployments can migrate their
   snapshot data without losing it.
5. **In-component ambient zone scheduling.** Currently the
   `input_boolean.lighting_{zone}_ambient` toggles are driven by external
   automations. The component could own this with a per-zone schedule
   (sun-based, time-based, manual override).
6. **Intermediate dim-before-off motion fade.** Step the brightness down
   in two stages so the user has time to notice and re-trigger motion
   before the room goes fully dark.
7. **ConfigEntry-based integration.** Convert from YAML-only setup to
   a ConfigFlow-based integration. This would let the component register
   a proper HA "device" per area, so Settings → Devices → <Area> →
   Create dashboard produces a Lovelace card automatically.
   Today entities are grouped via HA *areas* (Settings → Areas), which
   also supports dashboard auto-generation but is a different UX path.
   Either way, generated cards leave out hidden entities, and per-area
   entities register hidden (see [Entity visibility](#entity-visibility)).

## Testing

The component has two test layers:

- **Pure unit tests** — no HA dependency, fast. Cover `scene_machine`,
  `area_state`, `timer_manager`, `circadian`, `motion_condition` (and its schema),
  `cluster_dispatch`, `leader_follower_controller` (and its schema),
  and `translations`. Located directly under
  `custom_components/area_lighting/tests/`.
- **Integration tests** — run against a real HA instance via
  `pytest-homeassistant-custom-component`. Cover controller behavior,
  event handlers, persistence, validation, and edge cases. Located
  under `custom_components/area_lighting/tests/integration/`.

The `pyproject.toml` at the repo root owns the pytest configuration.
Run tests from the repo root:

```bash
uv sync --extra dev
uv run pytest -n auto
```

`-n auto` runs tests in parallel via `pytest-xdist`. `.python-version`
pins Python 3.14, which Home Assistant 2026.3 and later require. That is
also the oldest release `hacs.json` allows.

If tests fail with import errors from `homeassistant.*`, bump
`pytest-homeassistant-custom-component` in `pyproject.toml` to match
your HA core version and re-run `uv sync --extra dev`.

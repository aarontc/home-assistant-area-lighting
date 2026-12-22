# Configuration Reference

This document is the complete specification of `area_lighting.yaml` — every
key, its type, validation rules, defaults, and runtime semantics. For the
rationale behind *why* a feature exists, see [`README.md`](README.md).

- Schema source: [`custom_components/area_lighting/config_schema.py`](custom_components/area_lighting/config_schema.py)
- Dataclass models (how keys normalize into Python state): [`custom_components/area_lighting/models.py`](custom_components/area_lighting/models.py)
- Role / scene / mode constants: [`custom_components/area_lighting/const.py`](custom_components/area_lighting/const.py)

---

## Top-level structure

`area_lighting` config lives under the `area_lighting:` key in
`configuration.yaml` (or a YAML package):

```yaml
area_lighting:
  areas: [...]            # required, list of areas
  animations: {...}       # optional, named scene color palettes
  alert_patterns: {...}   # optional, named flash/alert animations
  circadian: {...}        # optional, circadian curve and update timing
  scene_self_heal: true   # optional, default true
```

| Key               | Type                              | Required | Description |
|-------------------|-----------------------------------|----------|-------------|
| `areas`           | list of [area](#area)              | **yes**  | One entry per area/room managed by this integration. |
| `animations`      | dict of [animation](#animation)   | no (default `{}`) | Named color palettes that scenes may animate. |
| `alert_patterns`  | dict of [pattern](#alert-pattern)  | no (default `{}`) | Named flash/alert animations invocable from remotes, automations, or the `area_lighting.alert` service. |
| `circadian`       | [circadian](#circadian)            | no (defaults below) | Color temperature bounds of the circadian curve, and how often and how slowly circadian lights follow it. |
| `scene_self_heal` | boolean                            | no (default `true`) | When `true`, out-of-band bulb divergences that look like glitches (Hue power-on defaults, RF dropouts, `unavailable` recovery) are silently re-asserted to the active scene target instead of latching the area to `manual`. Set to `false` to disable — all divergences latch `manual` as before. `area_lighting.reload` applies a change to running areas. See "Scene self-healing" in [`README.md`](README.md). |

Any other top-level key is rejected (`vol.PREVENT_EXTRA`).

### Config structure at a glance

```
area_lighting:
  areas:
    - id: <slug>
      name: <display name>
      # flags, timings, integrations:
      enabled, event_handlers, icon, special, ambient_lighting_zone,
      brightness_step_pct, night_fadeout_seconds,
      leader_area_id, follow_leader_deactivation
      # sub-lists:
      circadian_groups:   [...]
      lights:             [...]   # individual lights
      light_clusters:     [...]   # batch targets (e.g. Hue Zones)
      scenes:             [...]
      lutron_remotes:     [...]
      # motion / occupancy:
      motion_light_motion_sensor_ids:    [entity_id, ...]
      motion_light_conditions:           [...]
      motion_light_timer_durations:      { off, night_off }
      occupancy_light_sensor_ids:        [entity_id, ...]
      occupancy_light_timer_durations:   { off, night_off }
      light_sync_entity_ids:             [entity_id, ...]
      # inter-area:
      linked_motion: [...]
  alert_patterns:
    <pattern_name>:
      steps: [...]
      delay, repeat, start_inverted, restore
  animations:
    <animation_name>:
      period, transition
      palette: [...]
  circadian:
    min_colortemp, max_colortemp, interval, transition
  scene_self_heal: true   # optional, default true
```

---

## Area

One entry in the top-level `areas:` list. Every key below nests under an
entry in that list.

### Identity and flags

| Key                         | Type                  | Required | Default | Notes |
|-----------------------------|-----------------------|----------|---------|-------|
| `id`                        | string                | **yes**  | —       | Unique area slug used to form entity ids, such as `scene.{id}_{slug}`. Use lowercase letters and digits separated by single underscores (no leading, trailing or doubled `_`), because Home Assistant rejects such entity ids. The `__` prefix is reserved for internal storage. `global` and `area_lighting` are reserved because they collide with global master switch unique ids and entity ids, respectively, and `all` because `area_lighting.alert` reads it as every area. Quote boolean-looking values, for example `id: "off"`. |
| `name`                      | string                | **yes**  | —       | Human-readable label shown in the UI. |
| `enabled`                   | boolean               | no       | `true`  | `false` parses the area but creates no controller, entities, or handlers. |
| `event_handlers`            | boolean               | no       | `true`  | Wires motion/occupancy/remote/external-change listeners. Set to `false` only for areas you want to load quietly (test fixtures, transition states during migration) — disabling it turns the area into a no-op for most of what `area_lighting` does. |
| `icon`                      | string                | no       | —       | MDI icon name (e.g. `mdi:bedroom-outline`). |
| `special`                   | string                | no       | —       | Free-form marker used to exclude the area from bulk operations (e.g. `"global"`). |
| `ambient_lighting_zone`     | string                | no       | —       | Name of an `input_boolean.lighting_<zone>_ambient` helper that gates ambient activation for this area. |
| `brightness_step_pct`       | int, `1..100`         | no       | — (uses global default, 12) | Percentage of full brightness the brightest lit light moves per raise/lower press; the other lit lights move in proportion. Also the minimum dimming level every area light is brought up to when raise/lower fires in a fully-dark area. Override for areas that want finer or coarser steps. |
| `night_fadeout_seconds`     | float, `>= 0`         | no       | — (uses global default) | Per-area override for the night-mode fade transition duration. |
| `leader_area_id`            | string                | no       | —       | Slug of another area whose scene this area mirrors. Not chainable (see [leader/follower rules](#leaderfollower-rules)). |
| `follow_leader_deactivation`| boolean               | no       | `false` | When following a leader, also mirror its off/ambient transitions (default only mirrors active scenes). |

### `circadian_groups`

Brightness bounds and sleep options for the area's circadian lights. A light
joins a group through `lights[].circadian_group`. While the area is in the
`circadian` scene, area_lighting sets each grouped light from the
[circadian curve](#circadian) and its group. Groups create no entities.

```yaml
circadian_groups:
  - name: Warm
    min_brightness: 20
    max_brightness: 100
  - name: Stairs
    min_brightness: 10
    max_brightness: 55
    sleep_entity: select.theater_last_scene
    sleep_state: movie
    sleep_brightness: 5
    sleep_colortemp: 2700
```

| Key                | Type                     | Required | Default | Notes |
|--------------------|--------------------------|----------|---------|-------|
| `name`             | string                   | **yes**  | —       | Short label (e.g. `Warm`, `Cool`), unique within the area. Referenced from `lights[].circadian_group`. |
| `min_brightness`   | int, `1..100`            | no       | `1`     | Brightness percent at solar midnight. Must not be above `max_brightness`. |
| `max_brightness`   | int, `1..100`            | no       | `100`   | Brightness percent from sunrise to sunset. |
| `sleep_entity`     | entity_id                | no       | —       | While this entity's state is one of `sleep_state`, the group's lights get the sleep values instead of the curve. A missing entity counts as awake. |
| `sleep_state`      | string or list of string | with `sleep_entity` | — | States of `sleep_entity` that mean sleep. |
| `sleep_brightness` | int, `1..100`            | no       | `1`     | Brightness percent while sleeping. |
| `sleep_colortemp`  | int, `1000..10000`       | no       | `1000`  | Color temperature in kelvin while sleeping. |

Brightness follows the curve only at night. Between sunrise and sunset it is
`max_brightness`. From sunset to sunrise it is
`min + (max - min) * (100 + percent) / 100`, which falls from `max_brightness`
at sunset to `min_brightness` at solar midnight and climbs back by sunrise.

A change in the state of `sleep_entity` re-sends the group's lights that are
on, with a half-second transition. Attribute-only changes are ignored.

Validation rejects two groups with the same name in one area, and
`min_brightness` above `max_brightness`. The 2.x key `circadian_switches` is
rejected with a message naming `circadian_groups`.

### `lights` and `light_clusters`

Both lists use the same shape. `lights` is individual bulbs; `light_clusters`
is batch targets such as Hue Zones — listing a cluster alongside its members
lets the scene dispatcher coalesce per-light calls into one cluster call
when every member shares the same target state.

```yaml
lights:
  - id: light.bedroom_main
    roles: [dimming, color]
    circadian_group: Warm
    circadian_type: ct

light_clusters:
  - id: light.hue_zone_bedroom
    members:
      - light.bedroom_main
      - light.bedroom_nightstand
```

| Key                | Type                                    | Required | Default | Notes |
|--------------------|-----------------------------------------|----------|---------|-------|
| `id`               | entity_id                               | **yes**  | —       | HA entity id of the light (or zone/group for clusters). |
| `roles`            | list of string                          | no       | `[]`    | Subset of `color`, `dimming`, `white`, `night`, `movie`, `christmas`, `plant`. Used for selective scene targeting. Unknown values rejected. |
| `scenes`           | list of string                          | no       | `[]`    | If non-empty, the light participates **only** in the listed scene slugs. Empty list = participates in all scenes. Slugs are not checked against the area's declared scenes, so update them when you rename a scene. |
| `circadian_group`  | string                                  | no       | —       | Name of a circadian group declared on this area. Set together with `circadian_type`. The 2.x key `circadian_switch` is rejected with a message naming this one. |
| `circadian_type`   | `ct` \| `brightness` \| `rgb`           | no       | —       | What the circadian updates send: `ct` sends `brightness` and `color_temp_kelvin`, `rgb` sends `brightness` and `rgb_color`, `brightness` sends `brightness` only. Set together with `circadian_group`. |
| `members`          | list of entity_id                       | no       | `[]`    | Populated only on `light_clusters` entries. Lists the physical lights inside the cluster. |

#### Light roles

Valid role names (from `const.py`):

| Role       | Typical use |
|------------|-------------|
| `color`    | Color-capable bulb. |
| `dimming`  | Brightness-capable bulb. |
| `white`    | White/CT-only. |
| `night`    | Low-key / dim-friendly fixture (used by `night` scene). |
| `movie`    | Participates in the `movie` scene. |
| `christmas`| Participates in the `christmas` scene. |
| `plant`    | Grow-light / plant fixture. |

A light can carry any combination of roles.

### Circadian kelvin routes

Optional. When set, the listed lights are dispatched between
mutually-exclusive routes based on the circadian color temperature, but
only while the area's active scene is `circadian`.
Other scenes apply their `entities:` block as usual and ignore routing.

Use case: a fixture that mixes light sources with very different native
color temperatures (e.g. fluorescent tubes near 5000K and warm Hue
strips). The fluorescent runs when circadian's target is near its
native CT; the strips take over outside that band.

```yaml
circadian_kelvin_routes:
  crossfade_seconds: 2.0   # optional, default 2.0
  routes:
    - kelvin_range: [4500, 5500]
      lights: [light.kitchen_fluorescent]
    - lights:
        - light.kitchen_strip_1
        - light.kitchen_strip_2
        - light.kitchen_strip_3
```

| Key                  | Type                       | Required | Default | Notes |
|----------------------|----------------------------|----------|---------|-------|
| `crossfade_seconds`  | float `>= 0`               | no       | `2.0`   | Passed as `transition` to the `light.turn_on` / `light.turn_off` calls when the active route changes. `0` snaps. |
| `routes`             | list of [route](#route)     | **yes**  | —       | Mutually-exclusive route definitions. Must have ≥ 2 entries (one banded + one fallback). |

The 2.x key `source` is gone. Routes follow the color temperature that
area_lighting computes (`sensor.area_lighting_circadian`'s `colortemp`), and a
config that still sets `source` fails validation.

#### Route

| Key            | Type                       | Required | Notes |
|----------------|----------------------------|----------|-------|
| `kelvin_range` | `[lo, hi]` of ints `1000..10000` | no | Inclusive both ends. Required for banded routes; omit for the fallback. |
| `lights`       | list of entity_id (≥ 1)    | **yes**  | Lights driven by this route. Each must also appear in the area's `lights` or `light_clusters`. |

#### Semantics

- Routing is active **only while the area's scene is `circadian`.** Any
  other scene applies its `entities:` block exactly as today and
  bypasses the router. A route light cannot be a
  [`circadian: true`](#circadian-lights-in-a-scene) stanza. Re-entering circadian re-evaluates from the
  current color temperature.
- The router checks the circadian color temperature at each `interval`
  update of the [circadian](#circadian) block. The first banded route
  whose `kelvin_range` contains it is selected; if none match, the
  fallback is selected. A small hardcoded hysteresis (±25K) is applied
  around the currently-active banded route to suppress flapping at the
  boundary.
- When the active route changes, lights in the now-inactive route
  receive `light.turn_off` and lights in the now-active route receive
  `light.turn_on`, both with `transition: crossfade_seconds`.
- A route light takes its brightness and color from its own
  `circadian_group`. One with a group turns on with that group's
  circadian values and then follows the periodic updates. One without a
  group is only switched on and off.
- Lights listed in any route are left out when the area enters
  circadian. The router owns their on/off state while the circadian
  scene is active.
- At startup, an area in circadian keeps the route whose lights are on
  and turns on no route light that is off, unless the color temperature
  crossed into another route while Home Assistant was down.
- If the color temperature cannot be computed, the periodic updates
  stop and the active route stays. A route selection that runs anyway,
  such as on entering circadian, picks the fallback.

#### Validation rules (parse-time `vol.Invalid`)

1. `routes` must contain **exactly one** entry without `kelvin_range`
   (the fallback).
2. Banded `kelvin_range: [lo, hi]` requires `1000 ≤ lo ≤ hi ≤ 10000`.
3. Two banded ranges within one `routes` list may not overlap.
   Touching endpoints (`[4500, 5500]` and `[5500, 6500]`) overlap at
   5500 and are rejected.
4. Every entity id in `routes[].lights` must also appear in the
   area's `lights` or `light_clusters`.
5. A light may appear in at most one route.
6. `crossfade_seconds` is a float `≥ 0`.
7. `source` is rejected (removed in 3.0.0).

#### Soft warning

An area with `circadian_kelvin_routes` but no `circadian` scene logs a
`WARNING` at startup — the routing is inert until a `circadian` scene
is added.

#### Reload behavior

`area_lighting.reload` applies edits to `circadian_kelvin_routes`. An
area in circadian adopts its lights as they are, the same way it does at
startup, and reconciles against the new routes.

### `scenes`

Each scene declared here produces a `scene.{area_id}_{id}` entity.

```yaml
scenes:
  - id: reading
    name: Reading
    icon: mdi:book-open
    entities:
      light.bedroom_main:
        brightness: 255
        color_temp_kelvin: 4000
  - id: "off"
    name: "Off"
```

| Key             | Type                      | Required | Default | Notes |
|-----------------|---------------------------|----------|---------|-------|
| `id`            | string (slug)             | **yes**  | —       | Scene slug, unique within the area, that ends the scene entity id. Use lowercase letters and digits separated by single underscores (no leading, trailing or doubled `_`). Quote boolean-looking values, for example `id: "off"`. |
| `name`          | string                    | **yes**  | —       | Display label. Quote boolean-looking names, for example `name: "Off"`. |
| `icon`          | MDI icon                  | no       | —       | Validated by `cv.icon`. |
| `group_exclude` | list of entity_id         | no       | `[]`    | Lights that should **not** be affected when this scene activates. |
| `cycle`         | list of scene slugs       | no       | —       | Defines a favorite-button cycle sequence. Parsed but not yet wired to the on-button cycler (tracked in `TODO.md`). |
| `entities`      | free-form dict            | no       | —       | Per-light target state (`brightness`, `rgb_color`, `color_temp_kelvin`, …). Same shape HA uses for its own scene entities. A light's stanza may instead be `circadian: true`; see [circadian lights in a scene](#circadian-lights-in-a-scene). |
| `animations`    | list of animation names   | no       | `[]`    | Names from the top-level `animations` map. Requires an `entities` map. Duplicate and unknown names fail validation. |
| `occupancy_timeout` | boolean               | no       | `true`  | `false` stops the occupancy timer while the area is in this scene, so the scene stays on in an empty room until something turns it off. Entering the scene cancels a running timer. The scene is not ambient-like, so nothing else about it changes. |

An entity stanza may set `animate: false` only when its scene lists
animations. This leaves that light at its static scene target. See
[animation](#animation) for which lights animate and how colors replace
their targets.

#### Circadian lights in a scene

A stanza of `circadian: true` keeps that light on the
[circadian curve](#circadian) while the scene is active. The light gets
exactly what the `circadian` scene would send it, from its own
`circadian_group` and `circadian_type`, the group's bounds and sleep
options, and `number.area_lighting_circadian_min_brightness_reduction`.
The scene's other lights keep their static targets. For example, a
Christmas scene for cooking keeps the overheads on the curve and the
cabinet lights red and green:

```yaml
scenes:
  - id: christmas
    name: Christmas
    entities:
      light.kitchen_overhead_down: {circadian: true}
      light.kitchen_overhead_up: {circadian: true}
      light.kitchen_cabinet_fridge_up: {state: "on", brightness: 255, hs_color: [0, 100]}
      light.kitchen_cabinet_sink_up: {state: "on", brightness: 255, hs_color: [128, 100]}
```

A circadian stanza may set `min_brightness` and `max_brightness`, 1 to 100,
in place of its group's while the scene is active. Either may be set alone,
and the other comes from the group. The minimum brightness reduction lowers
the scene's `min_brightness` as it would the group's, and the group's sleep
options still win. The `circadian` scene keeps the group's bounds. To run
the overheads 15% dimmer in Christmas than their group's 45 to 60:

```yaml
      light.kitchen_overhead_down: {circadian: true, min_brightness: 38, max_brightness: 51}
```

Validation rejects:

- `circadian: false`. It is the default, so delete the key.
- `circadian: true` together with `state: "off"`, `brightness`, `effect`,
  `color_temp`, `color_temp_kelvin`, any color key, or `animate`. The schema
  fills in `state: "on"` itself.
- A light not declared in the area's `lights`, a `light_clusters` id, a light
  without `circadian_group` and `circadian_type`, and a light listed in
  `circadian_kelvin_routes`, directly or through a cluster.
- A light whose cluster has its own stanza in the same scene.
- `min_brightness` or `max_brightness` on a stanza without `circadian: true`,
  and a `min_brightness` above the `max_brightness` the light ends up with,
  counting the group's value for a bound the stanza does not set.

Errors name the area, the scene and the entity. A reload that fails these
checks raises and keeps the running configuration.

At runtime:

- The lights follow each periodic update while the area is in the scene.
  The updates stop when the area leaves the scene or goes `manual`, and
  when raise or lower dims it. `on` restores the scene and starts them
  again. Startup, reload and the end of an alert resume them.
- As in the `circadian` scene, a change to one of these lights does not
  latch `manual`, and self-heal does not reassert them. A change to a
  static light in the same scene still latches `manual`, and so does
  relighting a circadian light shed for demand response.
- They never animate, and they count toward demand-response shedding in
  declaration order like any scene light. A shed one stays off.
- `snapshot_scene` refuses a scene with circadian lights, because a snapshot
  would freeze one update's values. A snapshot stored earlier still gets the
  configured circadian stanzas laid over it. A stored cluster target that
  covers a circadian light passes to the cluster's other members instead.
- Kelvin routes do not apply inside such a scene.

`sensor.area_lighting_diagnostics` lists the lights currently on the curve
in `per_area.<area>.circadian_lights`, sorted. It is empty in the
`circadian` scene itself, which drives every grouped light.

#### Reserved scene slugs

A handful of scene slugs have special semantics in the integration. Every enabled area (other than one marked `special: global`) gets `scene.{area}_off` and `scene.{area}_circadian` entities whether or not it declares those scenes, and declaring one sets its display name. Declaring the other slugs below enables the behavior in the table. A few paths (the favorite button, ambient zones, holiday handling, circadian cycling) can also activate some of them undeclared, lighting the lights whose `scenes` list names the slug. Declaring `circadian` in every area is strongly recommended; the others are feature-gated.

| Slug                   | Must declare? | Effect if declared |
|------------------------|---------------|--------------------|
| `circadian`            | Strongly recommended. Required if you want the default-scene resolver to pick circadian. `linked_motion` can activate it either way. | Picked as the "normal on" scene by the default-scene resolver and most state transitions. Gets default icon `mdi:theme-light-dark`. |
| `off`                  | Optional. | `scene.{area}_off` exists either way and off transitions work either way; declaring `off` only sets the entity's display name. |
| `night`                | Only if using night mode. | Selected automatically when night mode is active; targeted by lights with the `night` role. |
| `ambient`              | Only if using ambient zones. | Activated by `ambient_lighting_zone` gating. |
| `daylight` + `evening` | Only as an alternative to `circadian`. Must declare **both together**. | The scene-machine uses them as a sun-position-driven fallback when `circadian` is not declared (`scene_machine.py:71-72`). |
| `christmas`, `halloween` | Only if using holiday mode. | Selected when `input_select.holiday_mode` is set to the matching value. An area without the matching scene treats that holiday as `none`. See [holiday scenes](#holiday-scenes). |
| `christmas_ambient`, `halloween_ambient` | Optional. Requires the matching `christmas` or `halloween` scene. | Takes the holiday's ambient role, so `christmas` lights only for people. See [holiday scenes](#holiday-scenes). |
| `off_internal`, `manual` | **Do not declare.** | Internal state slugs the controller uses to track non-user-activated states. Declaring them is ignored at best, confusing at worst. |

The default-scene resolver cascade (from `scene_machine.py`) is: `night` (if night mode) → `circadian` → `daylight`+`evening` (sun-position) → first generic scene alphabetically → no-op. So an area without any of these still loads, it just doesn't have an obvious "home" scene. The alphabetical fallback never picks `ambient` or a holiday scene.

#### Holiday scenes

A holiday scene has two jobs. It is the ambience an area shows while ambient
lighting is on, and it is what someone gets who walks in or presses a remote.
Red and green bulbs suit the first and are too dark for cooking. An area can
split the jobs by defining `<holiday>_ambient`, such as `christmas_ambient`,
next to `<holiday>`. The ambient scene then takes the ambience, and
`christmas` is for people, often with some lights on the
[circadian curve](#circadian-lights-in-a-scene):

```yaml
scenes:
  - id: christmas_ambient     # the decorative scene
    name: Christmas Ambient
    entities:
      light.kitchen_overhead_down: {state: "on", brightness: 255, hs_color: [128, 100]}
      light.kitchen_cabinet_fridge_up: {state: "on", brightness: 255, hs_color: [0, 100]}
  - id: christmas             # what people get
    name: Christmas
    entities:
      light.kitchen_overhead_down: {circadian: true}
      light.kitchen_cabinet_fridge_up: {state: "on", brightness: 255, hs_color: [0, 100]}
```

An area without `<holiday>_ambient` uses `<holiday>` for both jobs, as before.
Areas can adopt the split one at a time.

| What happens while Christmas is active | Split area | Unsplit area |
| --- | --- | --- |
| Motion from off; `on` from off, `manual` or an ambient scene; favorite | `christmas` | `christmas` |
| `on` from `christmas` | `circadian` | `circadian` |
| Ambience turns on with `input_select.ambient_scene` at `holiday` | `christmas_ambient` | `christmas` |
| Off or a timer's fade with ambience on and `ambient_scene` at `holiday` | `christmas_ambient` | `christmas`, or `ambient` from `christmas` |
| `input_select.holiday_mode` changes while the area is off | `christmas_ambient` | `christmas` |

In a split area `christmas` behaves like any other lit scene, and
`christmas_ambient` behaves like `ambient`:

- Motion in `christmas_ambient` steps up to `christmas` when
  `switch.<area>_motion_override_ambient` is on. Motion in `christmas` only
  resets the motion timer, and only when motion lit the scene.
- `christmas` arms the occupancy timer. `christmas_ambient` does not.
- A leader's `christmas` reaches its followers as a scene. A follower without
  that scene logs it at debug level. A leader's `christmas_ambient` reaches
  them as ambience.

Off follows these rules in order. Ambience is on when the area's ambience
switch and its zone boolean are both on.

1. A scene that ambience lit (`ambient`, `<holiday>` or `<holiday>_ambient`)
   turns off.
2. With ambience on:
   1. In an unsplit area, a `christmas` that ambience did not light falls
      back to `ambient`, or turns off without one, so off never relights the
      scene it leaves.
   2. A `christmas_ambient` that ambience did not light turns off, as such an
      `ambient` does.
   3. Any other scene, a split area's `christmas` included, goes to the
      holiday's ambient scene when `ambient_scene` is `holiday` and a holiday
      is active, and to `ambient` otherwise. Ambience then owns it, so it
      turns off when ambience does.
3. Otherwise the area turns off.

A change to `input_select.holiday_mode` lights an off area's ambient scene
for the new holiday. An area in a holiday scene that a holiday change lit
moves to the new holiday's ambient scene, and turns off when the mode
becomes `none`. A scene a person chose is left alone.

#### Moody ambience

With `input_select.ambient_scene` at `moody` and a holiday on, ambience
lights the holiday's moody scene, such as `christmas_moody`, in place of
its ambient scene. An area without that scene stays off, even one with
`ambient`. With no holiday on, `moody` behaves as `ambient`.

- Off or a timer's fade with ambience on goes to `christmas_moody`. Off in
  `ambient`, `christmas_ambient` or `christmas_moody` turns the area off,
  whoever lit it.
- The zone boolean or the area's ambience switch turning on lights
  `christmas_moody` in an off area, and turning off turns off a
  `christmas_moody` that ambience lit.
- A change to `input_select.holiday_mode` lights an off area's moody scene
  for the new holiday. A moody scene that ambience or a holiday change lit
  moves to the new holiday's, or turns off where the area has none. With
  the holiday at `none`, ambience shows `ambient`.
- Changing `input_select.ambient_scene` moves every scene ambience or a
  holiday change lit to the new mode's scene, or turns it off where the
  area has none. An off area that the old mode left dark, such as one
  without `christmas_moody` when leaving `moody`, lights the new mode's
  scene while its ambience is on. An area someone turned off, and scenes a
  person picked, stay as they are.
- A `christmas_moody` that a holiday change lit stays on when the zone
  turns off, as a `christmas_ambient` lit that way does.

A `christmas_moody` that ambience or a holiday change lit behaves like
`christmas_ambient`. It is not occupied, motion steps up to `christmas`
when `switch.<area>_motion_override_ambient` is on, and a leader passes it
to followers as ambience. One a person picked, from a remote, the select or
`scene.turn_on`, behaves like any other lit scene, as before. The select's
`source` attribute shows which: `ambience` or `holiday` for the first.

Validation rejects `<holiday>_ambient` in an area without `<holiday>`. The
scene gets the holiday's icon. A `christmas_ambient` that lists `animations`
gets its own select, `select.area_lighting_christmas_ambient_animation`.

Limits:

- A follower mirrors a leader's `christmas_ambient` as its own `ambient`,
  not as its own `christmas_ambient`.
- A split area's `christmas` left on after `holiday_mode` moves to another
  holiday or `none` falls back to `ambient` at off.
- A holiday scene that ambience lit is not moved when `holiday_mode` changes,
  and not turned off when it becomes `none`.
- A reload that removes `circadian: true` from the active scene stops the
  updates for that light. It keeps its last values until the scene is next
  activated or self-heal applies the new target.

### `lutron_remotes`

Pico remotes associated with this area.

```yaml
lutron_remotes:
  - id: 9f2b1c0e4d5a6b7c8d9e0f1a2b3c4d5e
    name: Bedside Pico
    buttons:
      favorite:
        - reading
        - night
```

| Key                  | Type                                         | Required | Default | Notes |
|----------------------|----------------------------------------------|----------|---------|-------|
| `id`                 | string                                       | **yes**  | —       | The remote's Home Assistant device id (32 hex characters), the `device_id` in `lutron_caseta_button_event`. Find it in the URL of the remote's page under Settings → Devices & services → Devices. A missing device raises a startup warning. |
| `name`               | string                                       | **yes**  | —       | Human label for logs/UI. |
| `additional_actions` | dict                                         | no       | `{}`    | Free-form map of extra button→action hooks consumed by `event_handlers.py`. Not validated by this schema. |
| `buttons`            | dict                                         | no       | `{}`    | Per-button overrides: `favorite` and `"on"`. |

#### `buttons.favorite` override

Three forms are accepted; one is chosen per remote:

1. **Single scene slug** — always activates that area scene on favorite.
   ```yaml
   buttons: { favorite: night }
   ```
2. **List of scene slugs** — cycles through them on repeated presses.
   ```yaml
   buttons:
     favorite: [reading, night]
   ```
3. **Home Assistant scene entity id** — fires `scene.turn_on` on an external scene. Must be a single value (cannot appear inside a cycle list).
   ```yaml
   buttons: { favorite: scene.my_custom_reading }
   ```

Bare slugs are validated at parse time against the owning area's `scenes` list; unknown slugs raise `vol.Invalid`. If `buttons.favorite` is unset, the default holiday/night cycling logic in `scene_machine.py` applies.

#### `buttons."on"` sequence

A scene slug or list of scene slugs that the `on` button walks through before the usual `circadian` → sun position rotation. An active holiday scene still comes first. Quote the key: YAML reads a bare `on` as `true`, and validation rejects it with a message saying so.

```yaml
buttons:
  "on": [study]   # holiday (when active) → study → circadian → sun position
```

Each slug must be a scene the area defines, with no repeats. `off`, `circadian`, `daylight`, `evening`, `christmas` and `halloween` are rejected, because the cycle already places them. `christmas_ambient` and `halloween_ambient` are rejected too, because the `on` button never lights a holiday's ambient scene. Favorite cycles and `linked_motion` may name them. Night mode and a leader the area follows do not change where the sequence starts. Motion, dimmed restores and other remotes keep the default `on` behavior. The README's `on` section describes the full cycle.

### Motion lighting

```yaml
motion_light_motion_sensor_ids:
  - binary_sensor.bedroom_motion
motion_light_conditions:
  - entity_id: input_boolean.guest_mode
    state: "off"
  - entity_ids:
      - sensor.patio_illuminance
      - sensor.garden_illuminance
    aggregate: average
    below: 100
motion_light_timer_durations:
  off: "00:08:00"
  night_off: "00:05:00"
```

| Key                                | Type                                       | Required | Default | Notes |
|------------------------------------|--------------------------------------------|----------|---------|-------|
| `motion_light_motion_sensor_ids`   | list of entity_id                          | no       | —       | Absence disables motion lighting for the area. |
| `motion_light_conditions`          | list of [condition](#motion-light-condition) | no    | `[]`    | All conditions must hold for motion to activate lights. |
| `motion_light_timer_durations.off` | HA duration string                         | no       | 480 s   | Off delay after motion stops (day/normal). |
| `motion_light_timer_durations.night_off` | HA duration string                   | no       | 300 s   | Off delay during night mode. |

Duration strings accept any form `cv.string` allows HA to parse — typically
`HH:MM:SS` or plain seconds. Defaults live in `const.py`
(`DEFAULT_MOTION_OFF_SECONDS`, `DEFAULT_MOTION_NIGHT_OFF_SECONDS`).

#### Motion light condition

Each entry checks either a single entity or an aggregate over several.

| Key          | Type                              | Required | Default | Notes |
|--------------|-----------------------------------|----------|---------|-------|
| `entity_id`  | entity_id                         | either   | —       | Single-entity check. Mutually exclusive with `entity_ids`. |
| `entity_ids` | list of entity_id (≥ 1)           | either   | —       | Multi-entity aggregation. Requires `aggregate`. Cannot be used with `state`. |
| `aggregate`  | `average` \| `min` \| `max`       | required with `entity_ids` | — | Reduction over `entity_ids` before `above`/`below` comparison. |
| `state`      | string                            | no       | —       | Expected state (single-entity only). |
| `attribute`  | string                            | no       | —       | Attribute to read instead of state. |
| `above`      | float                             | no       | —       | Passes when value is strictly `>` this. |
| `below`      | float                             | no       | —       | Passes when value is strictly `<` this. |

Enforcement (from `_validate_motion_light_condition`):

- Exactly one of `entity_id` / `entity_ids` must be present.
- `entity_ids` implies `aggregate` (required) and disallows `state`.

### Occupancy lighting

Same shape as motion lighting but for the longer-window "someone is still
in the area" timer. No conditions list — occupancy is simpler.

| Key                                    | Type                    | Required | Default | Notes |
|----------------------------------------|-------------------------|----------|---------|-------|
| `occupancy_light_sensor_ids`           | list of entity_id       | no       | —       | Absence disables occupancy lighting. |
| `occupancy_light_timer_durations.off`  | HA duration string      | no       | 1800 s  | Default lives in `DEFAULT_OCCUPANCY_OFF_SECONDS`. |
| `occupancy_light_timer_durations.night_off` | HA duration string | no       | 1800 s  | Uses the same default. |

The `switch.{area_id}_occupancy_timeout_enabled` entity created by the
integration gates whether this timer starts at all. A scene with
`occupancy_timeout: false` stops it while the area is in that scene.

### `light_sync_entity_ids`

| Key                     | Type              | Required | Default | Notes |
|-------------------------|-------------------|----------|---------|-------|
| `light_sync_entity_ids` | list of entity_id | no       | `[]`    | While any is `on`, outside changes to the area's lights never latch `manual`, heal or turn the area off. |

Use it for a Hue entertainment area that a Sync Box streams to, such as
`binary_sensor.media_room_tv_entertainment_configuration`. Four seconds after
the last one stops being `on`, the area re-applies its scene. See "Light sync"
in the README.

### `linked_motion`

Couples motion in one area to scene activation in this area (used, for
example, to light the hallway when the bedroom wakes up).

```yaml
linked_motion:
  - remote_area: bedroom
    default:
      local_scene: circadian
      remote_scene: null
    when_remote_scene:
      night:
        local_scene: night
        remote_scene: night
```

| Key                 | Type                                        | Required | Default | Notes |
|---------------------|---------------------------------------------|----------|---------|-------|
| `remote_area`       | string                                      | **yes**  | —       | `id` of the area whose motion drives this link. |
| `default`           | [linked mapping](#linked-motion-mapping)    | **yes**  | —       | Applied when the remote area's scene doesn't match any `when_remote_scene` entry. |
| `when_remote_scene` | `{scene_slug: mapping}`                     | no       | `{}`    | Scene-specific override mappings, keyed by the remote area's current scene. That is `manual` while the remote area is in manual mode. |

#### Linked motion mapping

| Key            | Type                | Required | Default | Notes |
|----------------|---------------------|----------|---------|-------|
| `local_scene`  | string              | **yes**  | —       | Scene slug to activate in this area. |
| `remote_scene` | string \| `null`    | no       | `null`  | Scene slug to force on the remote area. `null` leaves the remote alone. |

### Leader/follower rules

The leader/follower pair (`leader_area_id` + `follow_leader_deactivation`)
is validated after all areas are parsed. The rules (from
`validate_leader_follower_graph`):

1. An area cannot lead itself.
2. `leader_area_id` must reference an existing area.
3. **No chaining** — if area B follows area A, area A cannot also follow
   anyone. This keeps leader/follower relationships at exactly one level
   deep.

Violations raise `vol.Invalid` with a precise message at startup.

---

## Circadian

Top-level `circadian:` sets the color temperature range of the circadian
curve and how circadian lights follow it. Every key is optional.

```yaml
circadian:
  min_colortemp: 2700
  max_colortemp: 5600
  interval: 60
  transition: 60
```

| Key             | Type                | Default | Notes |
|-----------------|---------------------|---------|-------|
| `min_colortemp` | int, `1000..10000`  | `2500`  | Kelvin from sunset to sunrise. Must not be above `max_colortemp`. |
| `max_colortemp` | int, `1000..10000`  | `5500`  | Kelvin at solar noon. |
| `interval`      | int seconds, `>= 1` | `300`   | Time between periodic updates of the circadian lights and of `sensor.area_lighting_circadian`. |
| `transition`    | float seconds, `0..6553` | `60` | Fade time of each periodic update. Entering circadian, a light turning on and a sleep change use 0.5 seconds instead. |

The curve's percent runs from -100 at solar midnight through 0 at sunrise
and sunset to +100 at solar noon. Sun times come from Home Assistant's
location and elevation. By day the color temperature rises linearly with the
percent from `min_colortemp` to `max_colortemp`, and all night it stays at
`min_colortemp`. Brightness comes from each light's
[circadian group](#circadian_groups).

`area_lighting.reload` applies a change to this block. Areas already in
circadian pick up the new values at the next update.

---

## Animation

Top-level `animations:` maps names to repeating scene palettes. Names use
lowercase letters and digits separated by single underscores, as scene ids
do. `off` is reserved for the select option that restores static scenes.

```yaml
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
```

| Key | Type | Required | Default | Notes |
|-----|------|----------|---------|-------|
| `period` | number, seconds | yes | none | At least 1. All areas use UTC epoch seconds divided by this period to determine their step. |
| `transition` | number, seconds | no | `period` | From 0 to `period`, inclusive. Lights without transition support jump between steps. |
| `palette` | list of palette entries | yes | none | At least one entry. |

Each palette entry requires exactly one of `hs_color`, `rgb_color`,
`xy_color` or `color_temp_kelvin`. It may also set `brightness`, an integer
from 1 to 255, and `weight`, an integer of at least 1 that defaults to 1.
Unknown keys fail validation. A palette brightness replaces the scene
brightness for that step; omitting it preserves the scene brightness.

The palette expands into slots by smooth weighted round robin. For example,
weights `red: 2`, `green: 2`, `white: 1` yield red, green, red, green, white.
Weighted palettes can put the same color on neighbouring lights.
The animated light at index `i` uses slot `(i + step) % slot_count`, where
`step = floor(unix_time / period)`. Indexes follow the order of the scene's
`entities` map.

A light animates only when its scene stanza has `state: "on"` and one of
`hs_color`, `rgb_color`, `rgbw_color`, `rgbww_color` or `xy_color`. Lights
with `animate: false`, `circadian: true` lights and cluster entities are
excluded. Color-temperature
lights, dimmers and off lights keep their scene targets. For each animated
light, the palette color replaces all scene color keys and `color_mode`.
Other scene attributes, such as `effect`, stay in place.
When a snapshot includes `color_mode`, only `hs`, `rgb`, `rgbw`, `rgbww`
and `xy` modes animate. A white light stays white even if its snapshot also
contains `hs_color`. Activations skip cluster entities while an animation
is selected.

Each animated scene id creates
`select.area_lighting_<scene_id>_animation`. Its options are `off` followed
by the union of animations listed by enabled areas for that scene id, in
config order. Its name uses the first enabled area's scene name. The initial
choice is the first animation an enabled area lists. The choice persists across
restarts. Reload falls back to that default if a saved choice disappears,
and removes the select if no area offers animations for that scene id.

The selection applies to every area currently in that scene. Areas that
do not list the selected animation show their static scene. Selecting
`off` restores static colors with the default scene transition. Selecting
an animation applies its current step with its configured transition. An
area is left alone when its effective animation does not change.
Normal activations keep the caller's transition, or the default 0.5 seconds.
Ticks and reapplication after a selection change or reload use the animation
transition. A slow activation catches up immediately if it misses the next
step boundary. Setting the area's last-scene select starts the ticks too.
Alerts and dimming pause it; alert completion and `lighting_on` resume it.
Manual changes and leaving the scene stop it. Demand-response shedding
still applies on every step. Reload restarts a scene's animation under the
new config. A slow send causes an overlapping step to be skipped.
Manual color and brightness changes stop the animation even with self-heal
enabled and a transition equal to the period. After the command grace
period, reports must stay within 0.03 xy units of the segment between the
previous and current colors, and within their brightness range with a
tolerance of 10. Reports without xy use endpoint matching. Recovery from
`unavailable` or `unknown` still heals. The post-settle self-check waits for
each light's current transition and grace period before reasserting it.

`snapshot_scene` refuses scenes with animations, even when their select is
`off`, and scenes with `circadian: true` lights. A snapshot stored before animations were configured still receives
the overlay. Each area's diagnostic `animation` is the running animation's
`name` and current `step`, or `null` while none is running.

## Alert pattern

Top-level `alert_patterns:` is a dict keyed by pattern name. Each value is
an animation description. Patterns are invoked via the
`area_lighting.alert` service or from remote handlers.

```yaml
alert_patterns:
  alarm_flash:
    repeat: 10
    restore: true
    steps:
      - target: all
        state: "on"
        brightness: 255
        rgb_color: [255, 0, 0]
      - target: all
        state: "off"
        delay: 0.5
```

### Pattern-level

| Key              | Type                | Required | Default | Notes |
|------------------|---------------------|----------|---------|-------|
| `steps`          | list of [step](#alert-step) (≥ 1) | **yes** | — | The animation itself. |
| `delay`          | float ≥ 0           | no       | `0.0`   | Wait this long before the first step (seconds). |
| `repeat`         | int ≥ 1             | no       | `1`     | Number of times to cycle the step list. |
| `start_inverted` | boolean             | no       | `false` | Start the first cycle with state flipped — useful for alternating-off/on blinks. |
| `restore`        | boolean             | no       | `true`  | Return lights to their pre-alert state at the end. |

### Alert step

| Key                | Type                                  | Required | Default | Notes |
|--------------------|---------------------------------------|----------|---------|-------|
| `target`           | `all` \| `color` \| `white`           | **yes**  | —       | Which subset of lights this step touches. |
| `state`            | `on` \| `off`                         | **yes**  | —       | Turn lights on or off for this step. |
| `delay`            | float ≥ 0                             | no       | `0.0`   | Seconds between the previous step and this one. |
| `brightness`       | int, `0..255`                         | no       | —       | Only meaningful when `state: on`. |
| `rgb_color`        | `[R, G, B]` (three ints)              | no       | —       | Colour. One of `rgb_color` / `hs_color` / `xy_color` at most. |
| `hs_color`         | `[H, S]` (floats)                     | no       | —       | Alternative to `rgb_color`. |
| `xy_color`         | `[X, Y]` (floats)                     | no       | —       | Alternative to `rgb_color`. |
| `color_temp_kelvin`| int, `1000..10000`                    | no       | —       | For white/CT targets. |
| `transition`       | float ≥ 0                             | no       | —       | Fade duration (seconds). |

---

## Worked example

A small but realistic two-area setup showing the common shapes:

```yaml
area_lighting:
  areas:
    - id: bedroom
      name: Bedroom
      event_handlers: true
      icon: mdi:bed
      brightness_step_pct: 8

      circadian_groups:
        - name: Warm
          min_brightness: 20
          max_brightness: 100

      lights:
        - id: light.bedroom_main
          roles: [dimming, color]
          circadian_group: Warm
          circadian_type: ct
        - id: light.bedroom_nightstand
          roles: [color, night]

      light_clusters:
        - id: light.hue_zone_bedroom
          members:
            - light.bedroom_main
            - light.bedroom_nightstand

      scenes:
        - id: circadian
          name: Circadian
          icon: mdi:white-balance-sunny
        - id: reading
          name: Reading
          icon: mdi:book-open
          entities:
            light.bedroom_main:
              brightness: 255
              color_temp_kelvin: 4000
        - id: night
          name: Night
          icon: mdi:weather-night
          entities:
            light.bedroom_nightstand:
              brightness: 40
              rgb_color: [255, 80, 0]
        - id: "off"
          name: "Off"

      lutron_remotes:
        - id: 9f2b1c0e4d5a6b7c8d9e0f1a2b3c4d5e
          name: Bedside Pico
          buttons:
            favorite: [reading, night]

      motion_light_motion_sensor_ids:
        - binary_sensor.bedroom_motion
      motion_light_conditions:
        - entity_id: sensor.bedroom_illuminance
          below: 50
      motion_light_timer_durations:
        off: "00:08:00"
        night_off: "00:04:00"

      occupancy_light_sensor_ids:
        - binary_sensor.bedroom_occupancy
      occupancy_light_timer_durations:
        off: "00:30:00"

    - id: hallway
      name: Hallway
      event_handlers: true

      lights:
        - id: light.hallway
          roles: [dimming, white]

      scenes:
        - id: circadian
          name: Circadian
        - id: night
          name: Night
        - id: "off"
          name: "Off"

      # When the bedroom senses motion and goes to `night`, follow it.
      linked_motion:
        - remote_area: bedroom
          default:
            local_scene: circadian
          when_remote_scene:
            night:
              local_scene: night

  alert_patterns:
    doorbell_flash:
      repeat: 3
      restore: true
      steps:
        - target: all
          state: "on"
          brightness: 255
          rgb_color: [0, 128, 255]
        - target: all
          state: "off"
          delay: 0.4
```

---

## Validation and error reporting

- Schema errors surface at Home Assistant startup as `Invalid config for [area_lighting]` log entries with the specific field and rule that failed.
- Post-parse semantic errors (unknown favorite slugs, leader/follower graph issues, circadian group and kelvin route rules, `circadian: true` stanzas) surface the same way, carrying the offending area id and the reason.
- `area_lighting.reload` re-reads `configuration.yaml` and applies it to the running areas without a restart. The same validators run first. If any fails, the service call raises the error and nothing changes. See "Reload" in [`README.md`](README.md) for what a reload applies.

## What's *not* configured here

These are runtime-adjustable entities the integration creates — set them via
the UI, services, or standard HA helpers, not here:

- `switch.{area_id}_motion_light_enabled` — per-area motion lighting toggle.
- `switch.{area_id}_motion_override_ambient` — suppress ambient scenes during motion.
- `switch.{area_id}_occupancy_timeout_enabled` — per-area occupancy-timer gate.
- `number.{area_id}_manual_fadeout_seconds` / `number.{area_id}_motion_fadeout_seconds` / `number.{area_id}_motion_timeout_minutes` / `number.{area_id}_motion_night_timeout_minutes` / `number.{area_id}_occupancy_timeout_minutes` / `number.{area_id}_occupancy_night_timeout_minutes` — live-tunable timer overrides.

The YAML defaults (`brightness_step_pct`, `night_fadeout_seconds`, the
`*_timer_durations` maps) seed these entities; after startup the entities
themselves are the source of truth.

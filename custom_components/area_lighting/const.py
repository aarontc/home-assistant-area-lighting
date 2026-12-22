"""Constants for the Area Lighting integration."""

DOMAIN = "area_lighting"

# Scene slugs
SCENE_AMBIENT = "ambient"
SCENE_CHRISTMAS = "christmas"
SCENE_CIRCADIAN = "circadian"
SCENE_DAYLIGHT = "daylight"
SCENE_EVENING = "evening"
SCENE_HALLOWEEN = "halloween"
SCENE_NIGHT = "night"
SCENE_OFF = "off"
SCENE_OFF_INTERNAL = "off_internal"
SCENE_MANUAL = "manual"

HOLIDAY_SCENES = frozenset({SCENE_CHRISTMAS, SCENE_HALLOWEEN})


def holiday_ambient_scene(holiday: str) -> str:
    """The slug of a holiday's ambient scene, such as christmas_ambient."""
    return f"{holiday}_ambient"


HOLIDAY_AMBIENT_SCENES = frozenset(holiday_ambient_scene(h) for h in HOLIDAY_SCENES)


def holiday_moody_scene(holiday: str) -> str:
    """The slug of a holiday's moody scene, such as christmas_moody."""
    return f"{holiday}_moody"


# Ambient-like only when ambience or a holiday change lit them; a person's
# pick is an ordinary scene.
HOLIDAY_MOODY_SCENES = frozenset(holiday_moody_scene(h) for h in HOLIDAY_SCENES)
# The sources that make a moody scene ambient-like.
MOODY_AMBIENT_SOURCES = frozenset({"ambience", "holiday"})
# Every scene ambience can light: ambient, both roles of each holiday and its
# moody scene.
AMBIENCE_SCENES = (
    frozenset({SCENE_AMBIENT}) | HOLIDAY_SCENES | HOLIDAY_AMBIENT_SCENES | HOLIDAY_MOODY_SCENES
)
AMBIENT_SCENES = frozenset({SCENE_AMBIENT})
OFF_SCENES = frozenset({SCENE_OFF, SCENE_OFF_INTERNAL})

# Light roles
ROLE_COLOR = "color"
ROLE_DIMMING = "dimming"
ROLE_WHITE = "white"
ROLE_NIGHT = "night"
ROLE_MOVIE = "movie"
ROLE_CHRISTMAS = "christmas"
ROLE_PLANT = "plant"

ALL_ROLES = frozenset(
    {
        ROLE_COLOR,
        ROLE_DIMMING,
        ROLE_WHITE,
        ROLE_NIGHT,
        ROLE_MOVIE,
        ROLE_CHRISTMAS,
        ROLE_PLANT,
    }
)

# Circadian types
CIRCADIAN_CT = "ct"
CIRCADIAN_BRIGHTNESS = "brightness"
CIRCADIAN_RGB = "rgb"

# Built-in circadian clock. The defaults are circadian_lighting's.
SIGNAL_CIRCADIAN_TICK = "area_lighting_circadian_tick"
DEFAULT_CIRCADIAN_MIN_COLORTEMP = 2500
DEFAULT_CIRCADIAN_MAX_COLORTEMP = 5500
DEFAULT_CIRCADIAN_INTERVAL_SECONDS = 300
DEFAULT_CIRCADIAN_TRANSITION_SECONDS = 60
# Fade for a scene activation that names none, turning on or off within it.
DEFAULT_ON_TRANSITION_SECONDS = 0.5
# Fade for a light brought into circadian (activation, demand-response relight).
CIRCADIAN_INITIAL_TRANSITION_SECONDS = DEFAULT_ON_TRANSITION_SECONDS
# A tick skips a light commanded this recently: its state is still settling.
CIRCADIAN_COMMAND_ECHO_SECONDS = 5
# Longest an alert's end waits for a circadian tick still sending commands.
CIRCADIAN_SETTLE_SECONDS = 30

# Remote button slugs
BUTTON_ON = "on"
BUTTON_OFF = "off"
BUTTON_RAISE = "raise"
BUTTON_LOWER = "lower"
BUTTON_FAVORITE = "favorite"

# Lutron subtype mapping (lutron uses "stop" for favorite)
LUTRON_SUBTYPE_MAP = {
    "on": BUTTON_ON,
    "off": BUTTON_OFF,
    "raise": BUTTON_RAISE,
    "lower": BUTTON_LOWER,
    "stop": BUTTON_FAVORITE,
}

# Default timer durations (seconds)
DEFAULT_MOTION_OFF_SECONDS = 480  # 8 minutes
DEFAULT_MOTION_NIGHT_OFF_SECONDS = 300  # 5 minutes
DEFAULT_OCCUPANCY_OFF_SECONDS = 1800  # 30 minutes

# Brightness adjustment step (D3).
# Integer-typed because HA's light.turn_on service schema for
# brightness_step_pct is int. 12 is rounded from 12.5%.
BRIGHTNESS_STEP_DEFAULT = 12
# Backwards-compat alias; new code should use BRIGHTNESS_STEP_DEFAULT.
BRIGHTNESS_STEP_PCT = BRIGHTNESS_STEP_DEFAULT
# How long a raise/lower press trusts the level it last sent a bulb over the
# bulb's reported level, while that report still shows the level from before
# the press. Hue bulbs took up to 1.4 s to report a step, and a second press
# inside that gap used to step from the stale level and change nothing.
BRIGHTNESS_STEP_REPORT_GRACE_SECONDS = 5
# Raise/lower presses run one at a time. A press waits this long for the one
# before it, then goes ahead, so a command that never returns cannot block
# every later press.
BRIGHTNESS_STEP_LOCK_TIMEOUT_SECONDS = 10

# Manual detection grace period (seconds after scene change)
MANUAL_DETECTION_GRACE_SECONDS = 4
# How long a light that came back from unavailable as off has to report on
# before the area counts as dark. A switch_as_x light reads off until its
# switch first reports.
RECOVERED_OFF_RECHECK_SECONDS = 300
# Manual detection brightness change threshold
MANUAL_DETECTION_BRIGHTNESS_THRESHOLD = 5

# Scene self-healing (glitch-aware divergence handling)
SCENE_HEAL_WINDOW_SECONDS = 60  # tier-2 glitch window after settle
SCENE_HEAL_MAX_ATTEMPTS = 3  # heals per bulb per attempt window
SCENE_HEAL_ATTEMPT_WINDOW_SECONDS = 300  # rolling window for the loop cap
SCENE_DRIFT_ISSUE_ID = "scene_drift_unhealable"

# Holiday mode entity
HOLIDAY_MODE_ENTITY = "input_select.holiday_mode"
HOLIDAY_MODE_NONE = "none"
AMBIENT_SCENE_ENTITY = "input_select.ambient_scene"
AMBIENT_SCENE_MODE_HOLIDAY = "holiday"
AMBIENT_SCENE_MODE_MOODY = "moody"

# Ambient zone entities
AMBIENT_ZONE_ENTITY_PREFIX = "input_boolean.lighting_"
AMBIENT_ZONE_ENTITY_SUFFIX = "_ambient"

# Circadian daylight enabled entity
CIRCADIAN_DAYLIGHT_ENABLED_ENTITY = "input_boolean.lighting_circadian_daylight_lights_enabled"

# Circadian kelvin routing
CIRCADIAN_KELVIN_HYSTERESIS = 25
DEFAULT_CIRCADIAN_KELVIN_CROSSFADE_SECONDS = 2.0

# Scene light attributes — the allowlist of per-light keys honored in a scene's
# `entities` block. light_targets.light_turn_on_data passes these through to
# light.turn_on, so Home Assistant performs any needed color-mode conversion
# (e.g. rgbw_color on an rgbww-only bulb). The exceptions: mired `color_temp`,
# which Home Assistant 2026.3 no longer accepts, is sent as kelvin, and only
# one color key is sent, chosen the way Home Assistant scenes choose it. This
# is the SINGLE source of truth: the config schema validates scene entity state
# against this same set, so an unsupported key (e.g. color_mode, or a typo)
# fails loudly at startup instead of being silently dropped at apply time.
# "state" is allowed in scene config too but handled separately (it selects
# turn_on vs turn_off rather than being a turn_on arg).
SCENE_LIGHT_ON_ATTRIBUTES = (
    "brightness",
    "color_temp_kelvin",
    "color_temp",
    "hs_color",
    "rgb_color",
    "rgbw_color",
    "rgbww_color",
    "xy_color",
    "effect",
)

"""Central motion / refresh-rate policy for the desktop UI.

Honest scope note
-----------------
PySide6 (Qt Widgets) does not expose ``QAnimationDriver``, so there is no public
way to raise the global animation tick of the Qt animation framework above its
~60 Hz default. ``QPropertyAnimation`` transitions therefore remain time-accurate
(they always reach their end value and look smooth for short transitions) but
their internal refresh is capped by Qt — this module cannot change that, and does
not pretend to.

What it *can* do, and does:
- detect the active monitor's refresh rate (``QScreen.refreshRate``) and expose a
  per-frame interval clamped to a sane range, so the *continuously* repainted,
  custom-painted widgets (waveform, pulse, visualiser) can be paced to the
  monitor instead of a hard-coded 60 Hz;
- provide a "reduced motion" flag (user setting, honoured app-wide) so durations
  collapse to 0 and continuous animations can be suspended for accessibility;
- give a single ``duration`` helper so every animation scales consistently and
  respects reduced motion.

The audio clock is never driven from here — playback timing is independent of the
display refresh rate, by design.
"""

from __future__ import annotations

from typing import Optional

# Clamp the per-frame cadence to a sane band. 180 Hz is the stated ceiling; going
# below 60 would make continuous animations choppy, above 180 wastes CPU for no
# perceptible gain in this UI.
MIN_HZ = 60.0
MAX_HZ = 180.0

_state = {
    'hz': 60.0,
    'reduced': False,
}


def set_refresh_hz(hz: float) -> float:
    """Record the active refresh rate (clamped) and return the stored value."""
    try:
        hz = float(hz)
    except (TypeError, ValueError):
        hz = 60.0
    if hz <= 0 or hz != hz:  # non-positive or NaN
        hz = 60.0
    _state['hz'] = max(MIN_HZ, min(MAX_HZ, hz))
    return _state['hz']


def refresh_hz() -> float:
    return _state['hz']


def frame_interval_ms() -> int:
    """Milliseconds between frames for a continuous animation at the current rate.

    At least 1 ms; e.g. 60 Hz -> 16, 120 Hz -> 8, 144 Hz -> 6, 180 Hz -> 5.
    """
    return max(1, round(1000.0 / _state['hz']))


def set_reduced_motion(flag: bool) -> None:
    _state['reduced'] = bool(flag)


def reduced_motion() -> bool:
    return _state['reduced']


def duration(ms: int) -> int:
    """Scale an animation duration, collapsing to 0 under reduced motion."""
    if _state['reduced']:
        return 0
    return max(0, int(ms))


def detect_from_app(app, settings=None) -> float:
    """Read the primary screen's refresh rate from a running QApplication.

    Also loads the reduced-motion preference from ``settings`` when given. Safe to
    call with a headless/offscreen app (falls back to 60 Hz). Returns the rate.
    """
    hz = 60.0
    try:
        screen = app.primaryScreen() if app is not None else None
        if screen is not None:
            r = screen.refreshRate()
            if r and r > 0:
                hz = r
    except Exception:
        hz = 60.0
    set_refresh_hz(hz)
    if settings is not None:
        try:
            set_reduced_motion(str(settings.value('reduceMotion', 'false')).lower() == 'true')
        except Exception:
            pass
    return _state['hz']

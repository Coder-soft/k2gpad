#!/usr/bin/env python3
"""Platform-neutral core for kb2pad: key map, right-stick math, and Engine."""
import collections
import math
import time


class Codes:
    """evdev-compatible numeric codes used by the Engine on every platform."""
    EV_SYN = 0
    EV_KEY = 1
    EV_REL = 2
    EV_ABS = 3
    SYN_REPORT = 0
    SYN_DROPPED = 3
    BUS_USB = 3

    KEY_ESC = 1
    KEY_1 = 2
    KEY_2 = 3
    KEY_BACKSPACE = 14
    KEY_TAB = 15
    KEY_Q = 16
    KEY_W = 17
    KEY_E = 18
    KEY_R = 19
    KEY_ENTER = 28
    KEY_LEFTCTRL = 29
    KEY_A = 30
    KEY_S = 31
    KEY_D = 32
    KEY_F = 33
    KEY_K = 37
    KEY_LEFTSHIFT = 42
    KEY_C = 46
    KEY_RIGHTSHIFT = 54
    KEY_LEFTALT = 56
    KEY_SPACE = 57
    KEY_F1 = 59
    KEY_F2 = 60
    KEY_F3 = 61
    KEY_F4 = 62
    KEY_F5 = 63
    KEY_F6 = 64
    KEY_F7 = 65
    KEY_F8 = 66
    KEY_F9 = 67
    KEY_F10 = 68
    KEY_F11 = 87
    KEY_F12 = 88
    KEY_RIGHTCTRL = 97
    KEY_RIGHTALT = 100
    KEY_UP = 103
    KEY_LEFT = 105
    KEY_RIGHT = 106
    KEY_DOWN = 108
    KEY_PAUSE = 119

    BTN_LEFT = 272
    BTN_RIGHT = 273
    BTN_MIDDLE = 274
    BTN_SIDE = 275
    BTN_EXTRA = 276
    BTN_A = 304
    BTN_B = 305
    BTN_X = 307
    BTN_Y = 308
    BTN_TL = 310
    BTN_TR = 311
    BTN_SELECT = 314
    BTN_START = 315
    BTN_MODE = 316
    BTN_THUMBL = 317
    BTN_THUMBR = 318

    ABS_X = 0
    ABS_Y = 1
    ABS_Z = 2
    ABS_RX = 3
    ABS_RY = 4
    ABS_RZ = 5
    ABS_HAT0X = 16
    ABS_HAT0Y = 17

    REL_X = 0
    REL_Y = 1
    REL_WHEEL = 8

    ecodes = {name: value for name, value in list(locals().items())
              if name.startswith(("KEY_", "BTN_")) and isinstance(value, int)}


e = Codes
VERSION = "1.0.1"
PAD_NAME = "kb2pad virtual Xbox 360 pad"
CHORD_MODS = {e.KEY_LEFTCTRL, e.KEY_LEFTALT, e.KEY_LEFTSHIFT}
CHORD_KEY = e.KEY_K
MOUSE_CHORD = {e.BTN_LEFT, e.BTN_RIGHT, e.BTN_MIDDLE}
WALK_KEY = e.KEY_LEFTCTRL

# --------------------------------------------------------------------------
# Mapping tables (edit to taste)
#   outputs are ("btn", code) | ("trig", axis_code) | ("dpad", dir)
# --------------------------------------------------------------------------
SOURCE_MAP = {
    e.KEY_SPACE:     ("btn", e.BTN_A),
    e.KEY_F:         ("btn", e.BTN_B),
    e.KEY_C:         ("btn", e.BTN_B),
    e.KEY_E:         ("btn", e.BTN_X),
    e.KEY_R:         ("btn", e.BTN_X),
    e.KEY_Q:         ("btn", e.BTN_Y),
    e.KEY_1:         ("btn", e.BTN_TL),
    e.KEY_2:         ("btn", e.BTN_TR),
    e.KEY_LEFTSHIFT: ("btn", e.BTN_THUMBL),
    e.KEY_ESC:       ("btn", e.BTN_START),
    e.KEY_TAB:       ("btn", e.BTN_SELECT),
    e.KEY_UP:        ("dpad", "up"),
    e.KEY_DOWN:      ("dpad", "down"),
    e.KEY_LEFT:      ("dpad", "left"),
    e.KEY_RIGHT:     ("dpad", "right"),
    e.BTN_LEFT:      ("trig", e.ABS_RZ),   # left mouse click -> RT
    e.BTN_RIGHT:     ("trig", e.ABS_Z),    # right mouse click -> LT
    e.BTN_MIDDLE:    ("btn", e.BTN_THUMBR),
    e.BTN_SIDE:      ("btn", e.BTN_TL),
    e.BTN_EXTRA:     ("btn", e.BTN_TR),
}
WHEEL_UP = ("btn", e.BTN_TR)
WHEEL_DOWN = ("btn", e.BTN_TL)
ALL_OUTPUTS = set(SOURCE_MAP.values()) | {WHEEL_UP, WHEEL_DOWN}


def clamp(v, lo, hi):
    return lo if v < lo else hi if v > hi else v


def to_axis(v):
    return int(round(clamp(v, -1.0, 1.0) * 32767))


def shape(x, y, deadzone, curve):
    m = math.hypot(x, y)
    if m < 1e-4:
        return 0.0, 0.0
    if m > 1.0:
        x, y, m = x / m, y / m, 1.0
    out = deadzone + (1.0 - deadzone) * (m ** curve)
    return x / m * out, y / m * out


def inverse_thumbstick(u, deadzone, curvature):
    """Inverse of Roblox's per-axis camera thumbstick curve:

        f = (|s| - deadzone) / (1 - deadzone)
        out = sign(s) * (exp(curvature*f) - 1) / (exp(curvature) - 1)

    Given the linear camera command u in [-1, 1], return the raw stick value s
    that makes the game produce exactly u.  Roblox ships deadzone=0.1 and
    curvature=2, so an un-inverted stick response is both dead near centre and
    exponentially boosted when pushed far.
    """
    if u == 0.0 or deadzone >= 1.0:
        return 0.0
    a = min(abs(u), 1.0)
    if curvature > 1e-9:
        f = math.log1p(a * math.expm1(curvature)) / curvature
    else:
        f = a
    s = deadzone + (1.0 - deadzone) * f
    return math.copysign(min(s, 1.0), u)



# --------------------------------------------------------------------------
# Translation engine
# --------------------------------------------------------------------------
class Engine:
    def __init__(self, args, pad):
        self.a = args
        self.pad = pad
        self.last_tick = time.monotonic()
        self.reset()

    # Right-stick pulse timing (seconds).  A short/isolated move must stay
    # nonzero long enough for a 30-60 Hz game loop to sample it, while a
    # sustained stream uses the smoothing window (look_drain).  Saturated
    # flicks are capped to a short drain instead of queueing a long tail.
    GUARD = 0.040           # min active time from burst start (~1 frame @30Hz, 2 @60Hz)
    DENSE_GAP = 0.025       # reports closer than this form a sustained stream
    RESET_GAP = 0.150       # silence longer than this starts a new gesture
    H_MAX_SPARSE = 0.100    # longest window for sparse low-rate reports
    H_CAP = 0.0167          # max saturated flick drain (~1 frame @60Hz)

    def reset(self):
        self.held = set()
        self.press_t = {}
        # Mouse counts not yet delivered to the stick, in counts (signed).
        # A report adds its counts and triggers an immediate velocity update;
        # pending counts are spread over a hold window.  Re-spreading the
        # remainder at every report makes a steady stream settle at its true
        # average rate (flat stick at any report rate) and preserves the time
        # integral.  The hold is widened to GUARD for short/isolated bursts so
        # small flicks cannot fall between game frames, and bounded on
        # saturation so a fast flick stops cleanly instead of coasting.
        self.px = 0.0
        self.py = 0.0
        self.vx = self.vy = 0.0
        self.pending = False
        self.due = None
        self.stop_at = None
        self.lx = self.ly = 0.0
        self.wq = collections.deque()
        self.w_out = None
        self.w_until = 0.0
        self.last_report_t = None
        self.burst_start = None
        self.burst_mode = None
        self._gap = None
        self.pad.neutral()

    def mouse(self, dx, dy, now):
        """Record one mouse report (displacement and arrival time)."""
        gap = None if self.last_report_t is None else max(0.0, now - self.last_report_t)
        self._gap = gap
        self.last_report_t = now
        if gap is None or gap > self.RESET_GAP:
            self.burst_start = now
            self.burst_mode = "isolated"
        elif gap <= self.DENSE_GAP:
            if self.burst_start is None:
                self.burst_start = now
            self.burst_mode = "dense"
        else:
            self.burst_start = now
            self.burst_mode = "sparse"
        self.px += dx
        self.py += dy
        self.pending = True
        self.due = now

    def next_deadline(self):
        """Next time the engine must tick (a report arrived, or the stick's
        remaining counts will run out)."""
        cands = []
        if self.pending and self.due is not None:
            cands.append(self.due)
        if self.stop_at is not None:
            cands.append(self.stop_at)
        return min(cands) if cands else None

    def _hold_window(self, now):
        """Return (hold, guard_left) for the current mouse burst."""
        if self.burst_mode == "sparse":
            gap = self._gap if self._gap is not None else 0.0
            base = max(self.GUARD, min(gap, self.H_MAX_SPARSE))
        elif self.burst_mode == "dense":
            base = max(getattr(self.a, "look_drain", 0.025), 1e-4)
        else:
            base = self.GUARD
        age = 0.0 if self.burst_start is None else max(0.0, now - self.burst_start)
        guard_left = max(0.0, self.GUARD - age)
        return max(base, guard_left), guard_left

    def _set_velocity(self, now):
        a = self.a
        full = a.full_speed / a.sens
        # Spread all pending counts over the hold window.  Because each report
        # re-spreads the still-pending remainder over the same window, a steady
        # stream settles at exactly its true average rate (flat stick signal at
        # any report rate), instead of pulsing once per report.  For a burst
        # younger than GUARD the window reaches to burst_start + GUARD so an
        # isolated tiny move or small fast flick still spans a game frame at
        # 30-60 Hz.
        hold, guard_left = self._hold_window(now)
        vx = self.px / (hold * full)
        vy = self.py / (hold * full)
        m = math.hypot(vx, vy)
        if m > 1.0:
            # The stick is already at full deflection.  Keep only a bounded
            # amount of pending displacement (one frame at 60 Hz, extended to
            # the short guard window for tiny bursts) and drop the overflow:
            # queueing it would make the camera keep turning long after the
            # mouse stopped.
            cap = max(self.H_CAP, guard_left) * full
            pm = math.hypot(self.px, self.py)
            if pm > cap:
                s = cap / pm
                self.px *= s
                self.py *= s
                pm = cap
            if pm > 1e-15:
                self.vx, self.vy = self.px / pm, self.py / pm
            else:
                self.vx = self.vy = 0.0
        else:
            self.vx, self.vy = vx, vy
        self._set_deadline(now)

    def _set_deadline(self, now):
        a = self.a
        full = a.full_speed / a.sens
        if abs(self.vx) < 1e-12 and abs(self.vy) < 1e-12:
            self.vx = self.vy = 0.0
            self.stop_at = None
            return
        times = []
        ok = True
        for p, v in ((self.px, self.vx), (self.py, self.vy)):
            if abs(v) > 1e-12:
                if p * v <= 0.0:
                    ok = False
                    break
                times.append(abs(p) / (abs(v) * full))
        self.stop_at = (now + min(times)) if (ok and times) else now

    def key_event(self, code, value, now):
        if value == 1:
            self.held.add(code)
            self.press_t[code] = now
        elif value == 0:
            self.held.discard(code)

    def wheel(self, v):
        out = WHEEL_UP if v > 0 else WHEEL_DOWN
        for _ in range(min(abs(v), 4)):
            if len(self.wq) < 16:
                self.wq.append(out)

    def _wheel_step(self, now):
        if self.w_out is not None and now >= self.w_until:
            self.w_out = None
            self.w_until = now + self.a.pulse_ms / 1000.0
        if self.w_out is None and now >= self.w_until and self.wq:
            self.w_out = self.wq.popleft()
            self.w_until = now + self.a.pulse_ms / 1000.0

    def apply_digital(self, now):
        self._wheel_step(now)
        on = {SOURCE_MAP[s] for s in self.held if s in SOURCE_MAP}
        if self.w_out is not None:
            on.add(self.w_out)
        for out in ALL_OUTPUTS:
            kind, code = out
            v = out in on
            if kind == "btn":
                self.pad.set(e.EV_KEY, code, int(v))
            elif kind == "trig":
                self.pad.set(e.EV_ABS, code, 255 if v else 0)
        hx = (("dpad", "right") in on) - (("dpad", "left") in on)
        hy = (("dpad", "down") in on) - (("dpad", "up") in on)
        self.pad.set(e.EV_ABS, e.ABS_HAT0X, hx)
        self.pad.set(e.EV_ABS, e.ABS_HAT0Y, hy)

    def _axis(self, neg, pos):
        n, p = neg in self.held, pos in self.held
        if n and p:
            return -1.0 if self.press_t.get(neg, 0) > self.press_t.get(pos, 0) else 1.0
        return -1.0 if n else (1.0 if p else 0.0)

    def _slew(self, cur, target, dt):
        a = self.a
        releasing = target == 0 or cur * target < 0 or abs(target) < abs(cur)
        t = a.release if releasing else a.attack
        step = dt / t if t > 0 else 2.0
        if cur < target:
            cur = min(cur + step, target)
        else:
            cur = max(cur - step, target)
        return 0.0 if (target == 0 and abs(cur) < 1e-3) else cur

    def tick(self, now):
        a = self.a
        prev_tick = self.last_tick
        dt = max(now - prev_tick, 1e-4)
        self.last_tick = now

        tx, ty = self._axis(e.KEY_A, e.KEY_D), self._axis(e.KEY_W, e.KEY_S)
        m = math.hypot(tx, ty)
        if m > 1.0:
            tx, ty = tx / m, ty / m
        if WALK_KEY in self.held:
            tx, ty = tx * a.walk, ty * a.walk
        self.lx = self._slew(self.lx, tx, dt)
        self.ly = self._slew(self.ly, ty, dt)
        lx, ly = shape(self.lx, self.ly, a.ls_dead, 1.0)

        full = a.full_speed / a.sens
        # ---- right stick: mouse displacement, no controller shaping --------
        # Each mouse report adds counts to signed buckets (px,py) and forces a
        # velocity update at its own timestamp (via next_deadline), not on the
        # fixed 250 Hz tick grid.  Velocity is pending_counts / hold_time, so a
        # steady stream integrates to exactly the counts received, and between
        # reports velocity stays constant instead of sawtoothing every tick.
        # A deadline stops the stick at the instant the bucket reaches zero.
        # Sub-frame bursts are held to GUARD for reliable game sampling; when
        # the stick saturates, excess counts beyond H_CAP are dropped instead
        # of queuing a long coasting tail after the mouse stops.
        eff_dt = dt
        if self.stop_at is not None and (self.vx or self.vy):
            if self.stop_at < now - 1e-12:
                eff_dt = max(0.0, min(dt, self.stop_at - prev_tick))
        if eff_dt > 0.0:
            npx = self.px - self.vx * full * eff_dt
            npy = self.py - self.vy * full * eff_dt
            if self.vx and self.px * self.vx > 0.0 and npx * self.vx <= 0.0:
                npx = 0.0
                self.vx = 0.0
            if self.vy and self.py * self.vy > 0.0 and npy * self.vy <= 0.0:
                npy = 0.0
                self.vy = 0.0
            self.px, self.py = npx, npy
        if abs(self.px) < 1e-6:
            self.px = 0.0
            if self.vx:
                self.vx = 0.0
        if abs(self.py) < 1e-6:
            self.py = 0.0
            if self.vy:
                self.vy = 0.0
        if self.pending:
            self.pending = False
            self.due = None
            self._set_velocity(now)
        elif self.vx or self.vy:
            if self.px == 0.0 and self.vx or self.py == 0.0 and self.vy:
                if self.px == 0.0:
                    self.vx = 0.0
                if self.py == 0.0:
                    self.vy = 0.0
            if self.vx or self.vy:
                self._set_deadline(now)
            else:
                self.stop_at = None
        else:
            self.stop_at = None
        vx, vy = self.vx, self.vy
        # Invert Roblox's per-axis thumbstick response so the game's post-curve
        # camera command equals our linear vx,vy.  Without this the game's
        # deadzone (0.1) swallows small moves and its exponential curve (2)
        # makes far moves turn far more per count than slow ones.  Zero emits
        # zero so the stick still centres.
        dead = max(0.0, min(getattr(a, "game_deadzone", 0.0), 0.99))
        curv = max(0.0, getattr(a, "game_curve", 0.0))
        sx = inverse_thumbstick(vx, dead, curv)
        sy = inverse_thumbstick(vy, dead, curv)
        if a.invert_y:
            sy = -sy
        rx, ry = sx, sy
        self.pad.set(e.EV_ABS, e.ABS_X, to_axis(lx))
        self.pad.set(e.EV_ABS, e.ABS_Y, to_axis(ly))
        self.pad.set(e.EV_ABS, e.ABS_RX, to_axis(rx))
        self.pad.set(e.EV_ABS, e.ABS_RY, to_axis(ry))
        self.apply_digital(now)
        self.pad.flush()



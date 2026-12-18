import math
import types
import unittest

import kb2pad
from kb2pad import e

TICK = 1 / 250.0
STICK = 32767.0
FULL_SPEED = 12000.0         # counts/s that reach full stick at sens=1
FULL = FULL_SPEED            # full_speed / sens
GAME_DEADZONE = 0.10         # Roblox CameraInput K_DEADZONE
GAME_CURVE = 2.0             # Roblox CameraInput K_CURVATURE
DRAIN = 0.025


def game_camera(s):
    """Exact inverse-free model of Roblox CameraInput's right-stick response:
    per-axis linear deadzone 0.1 then exponential curve curvature 2."""
    a = abs(s)
    if a <= GAME_DEADZONE or a < 1e-12:
        return 0.0
    f = min((a - GAME_DEADZONE) / (1.0 - GAME_DEADZONE), 1.0)
    return math.copysign(math.expm1(GAME_CURVE * f) / math.expm1(GAME_CURVE), s)


class FakePad:
    def __init__(self):
        self.cur = {}

    def set(self, etype, code, value):
        self.cur[(etype, code)] = value

    def flush(self):
        pass

    def neutral(self):
        pass


def make_engine(**over):
    d = dict(full_speed=FULL_SPEED, sens=1.0, ls_dead=0.10,
             attack=0.02, release=0.015, walk=0.5, pulse_ms=50.0,
             invert_y=False, tick_hz=250.0, look_drain=DRAIN,
             game_deadzone=GAME_DEADZONE, game_curve=GAME_CURVE)
    d.update(over)
    pad = FakePad()
    eng = kb2pad.Engine(types.SimpleNamespace(**d), pad)
    eng.last_tick = 0.0
    return eng, pad


def run(mouse_events, duration, game_hz=60.0, phase=0.0, **over):
    """Drive the engine for `duration` seconds with a list of (t, dx, dy) mouse
    events.  Returns (sig_x, sig_y, game_x, game_y, samples):
      sig   = exact time-integral of the camera command after the game's own
              right-stick curve, in full-stick seconds;
      game  = what a 60 Hz frame-sampled game sees starting at `phase`;
      samples = (t, abs_rx, abs_ry) as sampled at game_hz."""
    eng, pad = make_engine(**over)
    evs = sorted(mouse_events)
    ei = 0
    gdt = 1.0 / game_hz
    cur_x = cur_y = 0.0
    sig_x = sig_y = game_x = game_y = 0.0
    last_sig_t = 0.0
    samples = []
    next_frame = phase
    next_tick = 0.0
    t = 0.0
    while True:
        cand = [duration, next_tick]
        if ei < len(evs):
            cand.append(evs[ei][0])
        dl = eng.next_deadline()
        if dl is not None:
            cand.append(dl)
        if next_frame < duration - 1e-12:
            cand.append(next_frame)
        tn = min(c for c in cand if c >= t - 1e-12)
        if tn >= duration - 1e-12:
            break
        while ei < len(evs) and evs[ei][0] <= tn + 1e-12:
            et = evs[ei][0]
            dx = dy = 0.0
            while ei < len(evs) and abs(evs[ei][0] - et) <= 1e-9:
                dx += evs[ei][1]
                dy += evs[ei][2]
                ei += 1
            if dx or dy:
                eng.mouse(dx, dy, et)
        dl = eng.next_deadline()
        if tn + 1e-12 >= next_tick or (dl is not None and tn + 1e-12 >= dl):
            sig_x += cur_x * (tn - last_sig_t)
            sig_y += cur_y * (tn - last_sig_t)
            last_sig_t = tn
            eng.tick(tn)
            rx = pad.cur.get((e.EV_ABS, e.ABS_RX), 0)
            ry = pad.cur.get((e.EV_ABS, e.ABS_RY), 0)
            cur_x = game_camera(rx / STICK)
            cur_y = game_camera(ry / STICK)
            if tn + 1e-12 >= next_tick:
                next_tick += TICK
                while next_tick <= tn + 1e-12:
                    next_tick += TICK
        if next_frame < duration - 1e-12 and next_frame <= tn + 1e-12:
            rx = pad.cur.get((e.EV_ABS, e.ABS_RX), 0)
            ry = pad.cur.get((e.EV_ABS, e.ABS_RY), 0)
            samples.append((next_frame, rx, ry))
            game_x += cur_x * gdt
            game_y += cur_y * gdt
            next_frame += gdt
        t = tn
    sig_x += cur_x * (duration - last_sig_t)
    sig_y += cur_y * (duration - last_sig_t)
    return sig_x, sig_y, game_x, game_y, samples


def run_phased(mouse_events, duration, phases=9, **over):
    """Average the 60 Hz frame-sampled camera over game-frame phases (a real
    game's frame clock has arbitrary phase relative to the mouse)."""
    vals = [run(mouse_events, duration, phase=i * 0.002, **over) for i in range(phases)]
    return tuple(sum(v[k] for v in vals) / phases for k in range(4))


def spread(total, duration, report_hz=125.0, axis=0):
    """`total` counts delivered evenly over `duration` s at `report_hz`."""
    n = max(1, int(round(duration * report_hz)))
    per = total / n
    step = duration / n
    return [(k * step, per if axis == 0 else 0.0, per if axis == 1 else 0.0)
            for k in range(n)]


def expected(counts):
    return counts / FULL


class RightStickMouseLookTest(unittest.TestCase):
    def assertClose(self, got, want, tol=0.01):
        self.assertLess(abs(got - want), tol * abs(want),
                        f"got {got}, expected {want}")

    def test_exact_delivery_regardless_of_speed(self):
        # Same displacement slow, fast and as a saturating flick must all
        # deliver exactly counts/FULL to the camera (old code compressed fast
        # flicks by ~72% and boosted slow motion ~2x via the deadzone floor).
        for total, dur in ((100, 0.20), (100, 0.025), (300, 0.020)):
            sx, _, _, _, _ = run(spread(total, dur), dur + 0.6)
            self.assertClose(sx, expected(total), 0.01)

    def test_speed_invariance(self):
        slow, _, _, _, _ = run(spread(100, 0.20), 0.60)
        fast, _, _, _, _ = run(spread(100, 0.025), 0.60)
        self.assertClose(fast, slow, 0.01)

    def test_125hz_reports_not_halved_or_lost(self):
        sx, _, _, _, _ = run(spread(500, 0.25), 0.80)
        self.assertClose(sx, expected(500), 0.01)

    def test_steady_motion_is_not_flickering_at_60hz(self):
        _, _, _, _, samples = run(spread(500, 0.25), 0.25)
        mid = [s[1] / STICK for s in samples if 0.03 <= s[0] <= 0.22]
        self.assertTrue(mid)
        for v in mid:
            self.assertGreater(abs(v), 0.15, f"stick stuttered: {mid}")

    def test_no_tail_after_mouse_stops(self):
        # A sub-saturation move must be ~fully settled within two frames.
        ev = spread(100, 0.20)
        at, _, _, _, _ = run(ev, 0.20 + 2 / 60.0)
        final, _, _, _, _ = run(ev, 0.60)
        self.assertClose(at, final, 0.02)

    def test_saturating_flick_never_overshoots(self):
        sx, _, _, _, _ = run(spread(300, 0.02), 0.60)
        self.assertClose(sx, expected(300), 0.01)

    def test_slow_motion_exact_no_deadzone_floor_or_swallow(self):
        sx, _, _, _, _ = run(spread(40, 0.20), 0.60)
        self.assertClose(sx, expected(40), 0.01)

    def test_linear_in_displacement(self):
        a1, _, _, _, _ = run(spread(100, 0.10), 0.60)
        a2, _, _, _, _ = run(spread(200, 0.10), 0.60)
        self.assertClose(a2, 2 * a1, 0.01)

    def test_fast_backward_looks_down_only_no_up_snap(self):
        _, sy, _, _, samples = run(spread(-300, 0.02, axis=1), 0.60)
        self.assertClose(sy, expected(-300), 0.01)
        self.assertLess(sy, 0)
        self.assertFalse(any(s[2] / STICK > 0.02 for s in samples),
                         "fast backward flick snapped the view up")

    def test_diagonal_keeps_direction_when_saturated(self):
        ev = spread(100, 0.02, axis=0) + spread(100, 0.02, axis=1)
        _, _, _, _, samples = run(ev, 0.60)
        moves = [(rx, ry) for _, rx, ry in samples if rx or ry]
        self.assertTrue(moves)
        for rx, ry in moves:
            share = abs(rx) / (abs(rx) + abs(ry))
            self.assertAlmostEqual(share, 0.5, delta=0.02)

    def test_small_slow_move_survives_game_deadzone(self):
        # Roblox applies a 0.1 linear deadzone + curvature-2 exponential curve
        # to the right stick.  Without inverting it, a slow move is swallowed.
        _, _, gx, _ = run_phased(spread(40, 0.20), 1.0)
        self.assertClose(gx, expected(40), 0.05)

    def test_micro_move_survives_game_deadzone(self):
        _, _, gx, _ = run_phased(spread(4, 0.10), 1.0)
        self.assertClose(gx, expected(4), 0.20)

    def test_far_quick_move_not_over_rotated_by_game_curve(self):
        # Without inverting the exponential curve, a far move turns much more
        # per count than a slow one ("moves more than I moved").  Use a fast
        # move below the stick's max turn rate so saturation capping does not
        # interfere with the curve check.
        _, _, slow, _ = run_phased(spread(40, 0.20), 1.0)
        _, _, far, _ = run_phased(spread(400, 0.04), 1.0)
        self.assertClose(far / 400, slow / 40, 0.08)
        self.assertClose(far, expected(400), 0.05)

    def test_far_move_does_not_trickle_after_stop(self):
        ev = spread(800, 0.04)
        _, _, at, _, _ = run(ev, 0.04 + 4 / 60.0)
        _, _, fin, _, _ = run(ev, 1.0)
        self.assertClose(at, fin, 0.05)

    def test_isolated_tiny_move_registers_at_all_frame_phases(self):
        # A sub-frame mouse pulse must survive arbitrary 30 and 60 Hz frame
        # phases (it stays active at least one full 30 Hz frame).
        want = expected(8)
        for game_hz in (60.0, 30.0):
            for i in range(12):
                phase = i / game_hz / 12.0
                _, _, gx, _, _ = run([(0.0, 8, 0)], 0.40,
                                     game_hz=game_hz, phase=phase)
                self.assertGreater(
                    gx, 0.5 * want,
                    f"tiny move lost at {game_hz:g}Hz phase {phase:.4f}: got {gx}")

    def test_small_fast_flick_registers_at_30hz_every_phase(self):
        # Two 1 kHz reports, 10 counts total over 2 ms: smaller than a 30 Hz
        # frame, but the guard pulse keeps it visible to the game loop.
        ev = [(0.0, 5, 0), (0.001, 5, 0)]
        want = expected(10)
        for i in range(12):
            phase = i / 30.0 / 12.0
            _, _, gx, _, _ = run(ev, 0.40, game_hz=30.0, phase=phase)
            self.assertGreater(
                gx, 0.5 * want,
                f"small fast flick lost at phase {phase:.4f}: got {gx}")

    def test_saturated_fast_flick_stops_promptly(self):
        # Saturation must not queue a long tail after the mouse stops.  The
        # excess over the stick's max turn rate is dropped, not coasted out.
        for ev, sens in ((spread(800, 0.04), 1.0),
                         (spread(1500, 0.05, report_hz=1000.0), 1.5)):
            last = max(t for t, _, _ in ev)
            sx, _, _, _, samples = run(ev, 0.50, game_hz=240.0, sens=sens)
            self.assertLessEqual(sx, expected(sum(e[1] for e in ev)),
                                 "saturated flick must not overshoot")
            self.assertGreater(sx, 0.25 * expected(sum(e[1] for e in ev)))
            late = [(t, rx, ry) for t, rx, ry in samples
                    if t > last + 0.025 and (rx or ry)]
            self.assertFalse(late, f"saturated flick kept moving after stop: {late[:4]}")

    def test_steady_125hz_motion_is_flat_at_60hz(self):
        # An exponential-per-tick pump pulsed at the 125 Hz report rate, which
        # aliased against 60 Hz frames into visible flicker.  A steady move
        # must sample as an almost constant camera command across frames.
        for report_hz in (125.0, 60.0):
            _, _, _, _, samples = run(spread(1000, 0.5, report_hz=report_hz), 0.5)
            vals = [game_camera(s[1] / STICK) for s in samples
                    if 0.15 <= s[0] <= 0.40]
            self.assertTrue(vals)
            mean = sum(vals) / len(vals)
            sd = (sum((v - mean) ** 2 for v in vals) / len(vals)) ** 0.5
            self.assertLess(sd / mean, 0.03,
                            f"flicker at {report_hz:g} Hz reports: cv={sd/mean:.3f}")

    def test_steady_motion_has_no_vertical_leak(self):
        # Pure horizontal motion must never emit a vertical command.
        _, _, _, gy, samples = run(spread(1000, 0.5), 0.5)
        self.assertLess(abs(gy), 1e-6)
        self.assertFalse(any(s[2] for s in samples))

    def test_jittered_report_timing_still_smooth(self):
        # Irregular USB/mouse report timing must not make the stick jump.
        # Each report carries the displacement accumulated since the previous
        # report, over the actual (jittered) interval between reports.
        t = 0.0
        ev = []
        pattern = [0.008, 0.006, 0.010, 0.007, 0.009, 0.008]
        i = 0
        while t < 0.5:
            dt = pattern[i % len(pattern)]
            t += dt
            ev.append((t, 1000.0 * dt, 0.0))
            i += 1
        _, _, _, _, samples = run(ev, 0.6)
        vals = [game_camera(s[1] / STICK) for s in samples
                if 0.15 <= s[0] <= 0.40]
        mean = sum(vals) / len(vals)
        self.assertLess(max(abs(v - mean) for v in vals) / mean, 0.05)

    def test_slow_stream_after_fast_stream_stays_smooth(self):
        # A fast 1000 Hz burst followed by a pause and a slow 125 Hz stream
        # used to poison the report-interval estimate, making each slow report
        # a short large spike with gaps between reports.
        fast = spread(120, 0.12, report_hz=1000.0)
        slow = [(t + 0.18, dx, dy)
                for t, dx, dy in spread(50, 0.20, report_hz=125.0)]
        sx, _, _, _, samples = run(fast + slow, 0.90)
        self.assertClose(sx, expected(170), 0.01)
        vals = [game_camera(s[1] / STICK) for s in samples
                if 0.25 <= s[0] <= 0.37]
        self.assertTrue(vals)
        mean = sum(vals) / len(vals)
        self.assertFalse(any(v == 0 for v in vals), f"slow stream dropped: {vals}")
        self.assertLess(max(abs(v - mean) for v in vals) / mean, 0.05,
                        f"slow stream spiked: {vals}")

    def test_invert_y_flips_camera_axis(self):
        _, sy, _, _, _ = run(spread(100, 0.05, axis=1), 0.60, invert_y=True)
        self.assertClose(sy, -expected(100), 0.01)


if __name__ == "__main__":
    unittest.main()


class WindowsPadMappingTest(unittest.TestCase):
    class _FakeGamepad:
        def __init__(self):
            self.pressed = set()
            self.released = set()
            self.calls = []
            self.updated = 0
            self.reset_calls = 0

        def press_button(self, button):
            self.pressed.add(button)
            self.released.discard(button)

        def release_button(self, button):
            self.pressed.discard(button)
            self.released.add(button)

        def left_joystick(self, x_value, y_value):
            self.calls.append(("left", x_value, y_value))

        def right_joystick(self, x_value, y_value):
            self.calls.append(("right", x_value, y_value))

        def left_trigger(self, value):
            self.calls.append(("lt", value))

        def right_trigger(self, value):
            self.calls.append(("rt", value))

        def update(self):
            self.updated += 1

        def reset(self):
            self.reset_calls += 1
            self.pressed.clear()

    @staticmethod
    def _fake_vg():
        names = [
            "A", "B", "X", "Y", "LEFT_SHOULDER", "RIGHT_SHOULDER", "BACK",
            "START", "GUIDE", "LEFT_THUMB", "RIGHT_THUMB", "DPAD_UP",
            "DPAD_DOWN", "DPAD_LEFT", "DPAD_RIGHT",
        ]
        button = types.SimpleNamespace(**{
            f"XUSB_GAMEPAD_{n}": 1 << i for i, n in enumerate(names)
        })
        created = {}

        def make_gamepad():
            created["pad"] = WindowsPadMappingTest._FakeGamepad()
            return created["pad"]

        vg = types.SimpleNamespace(XUSB_BUTTON=button, VX360Gamepad=make_gamepad)
        return vg, button, created

    def test_buttons_axes_and_dpad_translate_to_vgamepad(self):
        import kb2pad_win
        vg, b, created = self._fake_vg()
        pad = kb2pad_win.WindowsPad(vg_module=vg)
        gp = created["pad"]

        pad.set(e.EV_KEY, e.BTN_A, 1)
        pad.set(e.EV_ABS, e.ABS_X, -32767)
        pad.set(e.EV_ABS, e.ABS_Y, 1234)
        pad.set(e.EV_ABS, e.ABS_RX, 20000)
        pad.set(e.EV_ABS, e.ABS_RY, -20000)
        pad.set(e.EV_ABS, e.ABS_Z, 255)
        pad.set(e.EV_ABS, e.ABS_HAT0X, 1)
        pad.set(e.EV_ABS, e.ABS_HAT0Y, -1)
        pad.flush()

        self.assertIn(b.XUSB_GAMEPAD_A, gp.pressed)
        self.assertIn(b.XUSB_GAMEPAD_DPAD_RIGHT, gp.pressed)
        self.assertIn(b.XUSB_GAMEPAD_DPAD_UP, gp.pressed)
        self.assertIn(("left", -32767, 1234), gp.calls)
        self.assertIn(("right", 20000, -20000), gp.calls)
        self.assertIn(("lt", 255), gp.calls)
        self.assertIn(("rt", 0), gp.calls)

        # Releasing A and reversing the hat updates the virtual controller.
        pad.set(e.EV_KEY, e.BTN_A, 0)
        pad.set(e.EV_ABS, e.ABS_HAT0X, -1)
        pad.set(e.EV_ABS, e.ABS_HAT0Y, 0)
        pad.flush()
        self.assertNotIn(b.XUSB_GAMEPAD_A, gp.pressed)
        self.assertIn(b.XUSB_GAMEPAD_DPAD_LEFT, gp.pressed)
        self.assertNotIn(b.XUSB_GAMEPAD_DPAD_RIGHT, gp.pressed)
        self.assertNotIn(b.XUSB_GAMEPAD_DPAD_UP, gp.pressed)

        pad.neutral()
        self.assertEqual(gp.reset_calls, 1)

    def test_windows_vk_map_covers_game_keys_and_hotkeys(self):
        import kb2pad_win
        expected = {
            0x57: e.KEY_W, 0x41: e.KEY_A, 0x53: e.KEY_S, 0x44: e.KEY_D,
            0x70: e.KEY_F1, 0x77: e.KEY_F8, 0x78: e.KEY_F9, 0x1B: e.KEY_ESC,
            0xA0: e.KEY_LEFTSHIFT, 0x11: e.KEY_LEFTCTRL, 0x12: e.KEY_LEFTALT,
        }
        for vk, key in expected.items():
            self.assertEqual(kb2pad_win.VK_TO_KEY[vk], key)

#!/usr/bin/env python3
"""
kb2pad - keyboard + mouse -> virtual Xbox 360 controller.

Linux: evdev/uinput (no driver needed beyond /dev/uinput permissions).
Windows: global input hooks + ViGEmBus virtual Xbox 360 pad (install the
         bundled ViGEmBus driver if it is not already present).

  WASD  -> left stick (normalized diagonals, last-key-wins, short ramp)
  Mouse -> right stick (linear 1:1 look for normal speeds, no deadzone or
           curve inversion error and no coasting after stop; tiny flicks are
           held long enough for the game to sample, and excess displacement on
           a saturated flick is dropped rather than queued; see Engine.tick)
  Buttons are emitted the instant the event arrives.

Escape hatches while captured:
  Ctrl+Alt+Shift+K        toggle capture (works on any keyboard)
  F8 / F9                 toggle / quit (configurable)
  hold LEFT+RIGHT+MIDDLE mouse buttons for 1 s
  --auto-release N        hands everything back after N seconds
"""
import argparse
import os
import sys

from kb2pad_core import *  # re-export Engine/core helpers for tests and backends
from kb2pad_core import (ALL_OUTPUTS, CHORD_KEY, CHORD_MODS, MOUSE_CHORD,
                         PAD_NAME, SOURCE_MAP, VERSION, WALK_KEY, WHEEL_DOWN,
                         WHEEL_UP, Engine, e)


def build_parser():
    ap = argparse.ArgumentParser(description="Keyboard+mouse -> virtual Xbox 360 controller")
    ap.add_argument("--version", action="version", version=f"kb2pad {VERSION}")
    ap.add_argument("--list", action="store_true", help="list input devices (Linux) / driver status (Windows) and exit")
    ap.add_argument("--kbd", action="append", default=[], metavar="PATH",
                    help="Linux only: explicitly use this keyboard device path")
    ap.add_argument("--mouse", action="append", default=[], metavar="PATH",
                    help="Linux only: explicitly use this mouse device path")
    ap.add_argument("--start-on", action="store_true", help="enable capture at launch (default: start OFF)")
    ap.add_argument("--no-grab", action="store_true",
                    help="TEST MODE: drive the virtual pad without grabbing/suppressing physical input")
    ap.add_argument("--auto-release", type=float, default=0.0, metavar="SEC",
                    help="give devices back after SEC seconds")
    ap.add_argument("--debug-keys", action="store_true",
                    help="print every key press kb2pad receives (to find your hotkey)")
    ap.add_argument("--toggle-key", default="KEY_F8")
    ap.add_argument("--quit-key", default="KEY_F9")
    ap.add_argument("--tick-hz", type=float, default=250.0)
    ap.add_argument("--full-speed", type=float, default=12000.0,
                    help="mouse speed (counts/s) that reaches full stick; below it "
                         "the camera turns 1:1 in proportion to mouse distance. Keep "
                         "this above your normal flick speed so fast moves don't "
                         "saturate and trickle out after the mouse stops (default 12000)")
    ap.add_argument("--sens", type=float, default=1.0,
                    help="camera sensitivity multiplier (rotation per mouse count); "
                         "raising it lowers the mouse speed that saturates the stick")
    ap.add_argument("--game-deadzone", type=float, default=0.10, metavar="FRAC",
                    help="the game's right-stick linear deadzone to invert so small "
                         "mouse moves are not swallowed (Roblox: 0.1; 0 disables)")
    ap.add_argument("--game-curve", type=float, default=2.0, metavar="K",
                    help="the game's right-stick exponential curvature to invert so far "
                         "moves don't turn more per count (Roblox: 2; 0 = linear)")
    ap.add_argument("--look-drain-ms", type=float, default=25.0, metavar="MS",
                    help="smoothing window for sustained mouse motion; velocity stays "
                         "flat between reports and stops when the counts drain. Tiny "
                         "or short flicks are held at least 40 ms so 30/60 Hz games "
                         "sample them; excess counts on a saturated flick are capped "
                         "so the camera stops promptly (default 25).")
    ap.add_argument("--ls-dead", type=float, default=0.10,
                    help="left-stick (WASD movement) deadzone; camera look has none")
    ap.add_argument("--attack", type=float, default=0.020)
    ap.add_argument("--release", type=float, default=0.015)
    ap.add_argument("--walk", type=float, default=0.5)
    ap.add_argument("--pulse-ms", type=float, default=50.0)
    ap.add_argument("--invert-y", action="store_true")
    return ap


def main(argv=None):
    args = build_parser().parse_args(argv)
    args.look_drain = args.look_drain_ms / 1000.0
    for k in (args.toggle_key, args.quit_key):
        if k not in e.ecodes:
            sys.exit(f"unknown key name {k} (example: KEY_F8, KEY_F9, KEY_F1..KEY_F12)")
    if os.name == "nt":
        from kb2pad_win import run
    else:
        from kb2pad_linux import run
    run(args)


if __name__ == "__main__":
    main()

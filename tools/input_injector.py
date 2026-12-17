#!/usr/bin/env python3
"""Virtual keyboard + mouse for driving kb2pad in an isolated test.

Prints one JSON line with the created /dev/input paths, then reads JSON
commands from stdin:
  {"op":"move","dx":10,"dy":0}
  {"op":"key","code":"KEY_W","value":1}
  {"op":"stream","events":[[dt,dx,dy],...]}
  {"op":"quit"}
"""
import json
import sys
import time

from evdev import InputDevice, UInput, ecodes as e

KEY_CODES = [
    e.KEY_A, e.KEY_D, e.KEY_W, e.KEY_S, e.KEY_SPACE, e.KEY_F, e.KEY_C,
    e.KEY_E, e.KEY_R, e.KEY_Q, e.KEY_1, e.KEY_2, e.KEY_LEFTSHIFT,
    e.KEY_ESC, e.KEY_TAB, e.KEY_UP, e.KEY_DOWN, e.KEY_LEFT, e.KEY_RIGHT,
    e.KEY_LEFTCTRL, e.KEY_LEFTALT, e.KEY_K, e.KEY_F8, e.KEY_F9,
]


def main():
    kb = UInput(
        {e.EV_KEY: KEY_CODES},
        name="kb2pad-test-keyboard", vendor=0x1234, product=0x0001,
        version=1, bustype=e.BUS_USB,
    )
    mouse = UInput(
        {
            e.EV_REL: [e.REL_X, e.REL_Y, e.REL_WHEEL],
            e.EV_KEY: [e.BTN_LEFT, e.BTN_RIGHT, e.BTN_MIDDLE,
                       e.BTN_SIDE, e.BTN_EXTRA],
        },
        name="kb2pad-test-mouse", vendor=0x1234, product=0x0002,
        version=1, bustype=e.BUS_USB,
    )
    kb_path = kb.device.path
    mouse_path = mouse.device.path
    print(json.dumps({"kb": kb_path, "mouse": mouse_path}), flush=True)
    try:
        for line in sys.stdin:
            line = line.strip()
            if not line:
                continue
            cmd = json.loads(line)
            op = cmd.get("op")
            if op == "move":
                dx, dy = int(cmd.get("dx", 0)), int(cmd.get("dy", 0))
                if dx:
                    mouse.write(e.EV_REL, e.REL_X, dx)
                if dy:
                    mouse.write(e.EV_REL, e.REL_Y, dy)
                mouse.syn()
                print(json.dumps({"ok": True}), flush=True)
            elif op == "key":
                kb.write(e.EV_KEY, e.ecodes[cmd["code"]], int(cmd["value"]))
                kb.syn()
                print(json.dumps({"ok": True}), flush=True)
            elif op == "stream":
                events = cmd["events"]
                t0 = time.monotonic()
                acc = 0.0
                for i, (dt, dx, dy) in enumerate(events):
                    acc += float(dt)
                    target = t0 + acc
                    while True:
                        now = time.monotonic()
                        rem = target - now
                        if rem <= 0:
                            break
                        if rem > 0.0004:
                            time.sleep(rem - 0.0003)
                    if dx:
                        mouse.write(e.EV_REL, e.REL_X, int(dx))
                    if dy:
                        mouse.write(e.EV_REL, e.REL_Y, int(dy))
                    mouse.syn()
                print(json.dumps({"ok": True, "elapsed": time.monotonic() - t0}), flush=True)
            elif op == "quit":
                break
            else:
                print(json.dumps({"ok": False, "error": "unknown op"}), flush=True)
    finally:
        kb.close()
        mouse.close()


if __name__ == "__main__":
    main()

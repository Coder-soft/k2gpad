# kb2pad

Keyboard + mouse to virtual Xbox 360 controller for Linux and Windows.
Built for Roblox (Sober on Linux, the native Windows client on Windows), but
it works with any SDL/evdev/XInput game.

- **WASD** -> left stick (normalized diagonals, last-key-wins, short ramp)
- **Mouse** -> right stick, linear 1:1 look at normal speeds: no deadzone,
  curve, acceleration, or coasting. Short/isolated flicks are held for at
  least 40 ms so 30-60 Hz games reliably sample them, and a flick that
  saturates max stick speed drops the excess instead of queueing a long tail
  (so the camera still stops promptly).
- **Buttons** are emitted immediately:
  - `Space` A, `F`/`C` B, `E`/`R` X, `Q` Y
  - `1` LB, `2` RB, `LeftShift` left-stick click
  - `Esc` Start, `Tab` Back, arrows D-pad
  - Left click RT, right click LT, middle click right-stick click
  - Mouse side buttons / wheel -> LB / RB pulses
  - `LeftCtrl` = walk (half left-stick)

For Roblox, kb2pad inverts Roblox's right-stick deadzone (`0.10`) and
exponential curve (`2.0`) so the game's camera command is linear with mouse
movement. Override with `--game-deadzone` / `--game-curve` for other games.

## Quick start

Starts **OFF**. Nothing is grabbed or suppressed until you turn capture on.

Escape hatches while captured:

- `F8` (or `Ctrl+Alt+Shift+K`) toggles capture ON/OFF
- `F9` quits
- hold left + right + middle mouse buttons for 1 second
- `--auto-release N` releases after N seconds
- a watchdog releases automatically if the main loop stalls for 2 seconds

Common options:

```
python kb2pad.py --start-on --auto-release 120
python kb2pad.py --sens 1.5 --full-speed 12000
python kb2pad.py --invert-y --game-deadzone 0.10 --game-curve 2.0
python kb2pad.py --look-drain-ms 25
```

## Linux

Requires Python 3.10+ and `/dev/input` + `/dev/uinput` access. Usually your
user needs to be in the `input` group, and `/dev/uinput` must be writable:

```bash
sudo modprobe uinput
# make /dev/uinput accessible (or use the udev rule in the kb2pad docs/venv)
python -m venv .venv
. .venv/bin/activate
pip install -r requirements-linux.txt
python kb2pad.py
```

Optional udev rule:

```
KERNEL=="uinput", TAG+="uaccess"
```

Use `python kb2pad.py --list` to see detected keyboards/mice. `--kbd PATH`
and `--mouse PATH` select devices explicitly. `--no-grab` drives the virtual
pad without grabbing physical devices (test mode).

## Windows

1. Install the **ViGEmBus** driver if it is not already installed. The release
   ZIP includes `ViGEmBusSetup_x64.msi`; run it once and reboot if prompted.
   Alternatively download it from
   <https://github.com/nefarius/ViGEmBus/releases>.
2. Run `kb2pad-windows-x64.exe` from the release ZIP.

Physical keyboard and mouse input is captured with global Windows hooks and
suppressed while capture is on (unless `--no-grab` is passed). Mouse movement
is read with Raw Input, so look uses raw mouse counts, not accelerated cursor
coordinates. The virtual pad is a real XInput Xbox 360 controller via
ViGEmBus. If the game runs elevated, run kb2pad elevated as well.

`--kbd` / `--mouse` device paths are Linux-only; Windows capture covers all
physical keyboards and mice. Run from source with:

```powershell
py -m venv .venv
.venv\Scripts\activate
pip install -r requirements-windows.txt
python kb2pad.py
```

(`vgamepad`'s installer normally runs the ViGEmBus MSI during `pip install`;
set `VGAMEPAD_SKIP_VIGEMBUS_INSTALL=true` to skip that and install the driver
separately.)

## Building and releases

GitHub Actions runs the unit suite and a matrix build on Linux and Windows.
Pushing a tag such as `v1.0.0` publishes a GitHub Release with:

- `kb2pad-linux-x86_64.tar.gz` (standalone binary)
- `kb2pad-windows-x64.zip` (standalone `kb2pad-windows-x64.exe` + ViGEmBus
  installer)
- SHA-256 checksums for both archives

Both binaries are built with PyInstaller, so users do not need Python installed.

## Development

```bash
python -m unittest -v test_kb2pad.py
```

On Linux, `tools/browser_loop.mjs` drives an end-to-end loop (virtual mouse ->
kb2pad -> uinput pad -> real browser Gamepad API tester) and asserts that
steady, jittered, flick, and micro mouse motion stay smooth and responsive.

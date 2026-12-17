"""Linux backend: evdev device discovery, grabs, and uinput virtual pad."""
import fcntl
import os
import select
import signal
import struct
import sys
import threading
import time

from evdev import AbsInfo, InputDevice, UInput, list_devices

from kb2pad_core import (
    ALL_OUTPUTS, CHORD_KEY, CHORD_MODS, MOUSE_CHORD, PAD_NAME, SOURCE_MAP,
    WALK_KEY, WHEEL_DOWN, WHEEL_UP, Engine, e, inverse_thumbstick, shape,
    to_axis,
)

# _IOW('E', 0xa0, int) -- make evdev event timestamps use CLOCK_MONOTONIC so
# they can be compared directly with time.monotonic().
EVIOCSCLOCKID = 0x400445a0
CLOCK_MONOTONIC = 1


def set_monotonic_clock(dev):
    try:
        fcntl.ioctl(dev.fd, EVIOCSCLOCKID, struct.pack("i", CLOCK_MONOTONIC))
        return True
    except OSError:
        return False

# --------------------------------------------------------------------------
# Virtual controller
# --------------------------------------------------------------------------
class Pad:
    def __init__(self):
        stick = AbsInfo(0, -32768, 32767, 0, 0, 0)
        trig = AbsInfo(0, 0, 255, 0, 0, 0)
        hat = AbsInfo(0, -1, 1, 0, 0, 0)
        cap = {
            e.EV_KEY: [e.BTN_A, e.BTN_B, e.BTN_X, e.BTN_Y, e.BTN_TL, e.BTN_TR,
                       e.BTN_SELECT, e.BTN_START, e.BTN_MODE,
                       e.BTN_THUMBL, e.BTN_THUMBR],
            e.EV_ABS: [(e.ABS_X, stick), (e.ABS_Y, stick), (e.ABS_Z, trig),
                       (e.ABS_RX, stick), (e.ABS_RY, stick), (e.ABS_RZ, trig),
                       (e.ABS_HAT0X, hat), (e.ABS_HAT0Y, hat)],
        }
        self.ui = UInput(cap, name=PAD_NAME, vendor=0x045E, product=0x028E,
                         version=0x0110, bustype=e.BUS_USB)
        self.cur = {}
        self.dirty = False

    def set(self, etype, code, value):
        if self.cur.get((etype, code), 0) != value:
            self.cur[(etype, code)] = value
            self.ui.write(etype, code, value)
            self.dirty = True

    def flush(self):
        if self.dirty:
            self.ui.syn()
            self.dirty = False

    def neutral(self):
        for (t, c) in list(self.cur):
            self.set(t, c, 0)
        self.flush()

    def close(self):
        try:
            self.neutral()
        finally:
            self.ui.close()



# --------------------------------------------------------------------------
# Device handling
# --------------------------------------------------------------------------
def is_keyd_kbd(dev):
    return "keyd virtual keyboard" in (dev.name or "").lower()


def classify(dev):
    """Real, physical keyboards/mice, plus keyd's virtual keyboard (keyd owns the
    physical ones and re-publishes their keys there). Never anything else virtual."""
    name = (dev.name or "")
    if name == PAD_NAME:
        return set()
    if not is_keyd_kbd(dev) and ("virtual" in name.lower() or not dev.phys):
        return set()
    caps = dev.capabilities()
    keys = caps.get(e.EV_KEY, [])
    rel = caps.get(e.EV_REL, [])
    roles = set()
    if e.KEY_W in keys and e.KEY_A in keys and e.KEY_SPACE in keys:
        roles.add("kbd")
    if e.REL_X in rel and e.REL_Y in rel and e.BTN_LEFT in keys:
        roles.add("mouse")
    return roles


class App:
    def __init__(self, args):
        self.args = args
        self.pad = Pad()
        self.engine = Engine(args, self.pad)
        self.devs = {}          # fd -> (InputDevice, roles)
        self.grabbed = set()
        self.ignored = set()
        self.raw_down = set()   # physical key state, tracked even when not captured
        self.capturing = False
        self.pending_on = False
        self.pending_since = 0.0
        self.capture_since = 0.0
        self.chord_since = None
        self.heartbeat = time.monotonic()
        self.running = True
        self.perm_denied = 0
        self.keyd_seen = False
        self.toggle_key = e.ecodes[args.toggle_key]
        self.quit_key = e.ecodes[args.quit_key]

    # ---- discovery ---------------------------------------------------------
    def scan(self):
        paths = list_devices()
        self.ignored &= set(paths)
        known = {d.path for d, _ in self.devs.values()}
        if not self.keyd_seen and not (self.args.kbd or self.args.mouse):
            for p in paths:
                if p in known or p in self.ignored:
                    continue
                try:
                    dd = InputDevice(p)
                    nm = dd.name or ""
                    dd.close()
                except OSError:
                    continue
                if "keyd virtual keyboard" in nm.lower():
                    self.keyd_seen = True
                    print("[i] keyd detected: it owns the physical keyboards, so kb2pad uses keyd's virtual keyboard")
                    break
        for p in paths:
            if p in known or p in self.ignored:
                continue
            try:
                d = InputDevice(p)
            except PermissionError:
                self.perm_denied += 1
                self.ignored.add(p)
                continue
            except OSError:
                self.ignored.add(p)
                continue
            if self.args.kbd or self.args.mouse:
                roles = set()
                if p in self.args.kbd:
                    roles.add("kbd")
                if p in self.args.mouse:
                    roles.add("mouse")
            else:
                roles = classify(d)
                if self.keyd_seen and "kbd" in roles and not is_keyd_kbd(d):
                    roles.discard("kbd")     # keyd holds this one; it never produces events for us
            if not roles:
                self.ignored.add(p)
                d.close()
                continue
            set_monotonic_clock(d)
            os.set_blocking(d.fd, False)
            self.devs[d.fd] = (d, roles)
            print(f"[+] {d.name}  ({p})  as {'+'.join(sorted(roles))}")
            if self.capturing and not self.args.no_grab:
                try:                       # late device: best effort, never fatal
                    d.grab()
                    self.grabbed.add(d.fd)
                except OSError:
                    self.devs.pop(d.fd, None)
                    self.ignored.add(p)
                    d.close()

    def drop(self, fd):
        d, _ = self.devs.pop(fd)
        self.grabbed.discard(fd)
        self.ignored.add(d.path)            # no re-add churn
        self.raw_down.clear()
        print(f"[-] lost {d.name} ({d.path})")
        try:
            d.close()
        except OSError:
            pass
        if self.capturing:
            self.engine.reset()
            if not any("kbd" in r for _, r in self.devs.values()):
                print("[!] last keyboard is gone -> releasing everything")
                self.disable()

    # ---- grab / release --------------------------------------------------
    def _release_grabs(self):
        for fd in list(self.grabbed):
            try:
                self.devs[fd][0].ungrab()
            except Exception:
                pass
        self.grabbed.clear()

    def _grab_all(self):
        """All-or-nothing. Needs >=1 keyboard so the hotkeys can still be read."""
        kbd_ok = False
        for fd, (d, roles) in list(self.devs.items()):
            try:
                if not self.args.no_grab:
                    d.grab()
                self.grabbed.add(fd)
                kbd_ok = kbd_ok or "kbd" in roles
            except OSError as ex:
                self._release_grabs()
                print(f"[!] NOT ENABLED: cannot grab {d.name} ({d.path}): {ex}")
                print("    Nothing was grabbed. Your keyboard and mouse are untouched.")
                print("    Something else holds that device. Check:  pgrep -af kb2pad ;  sudo fuser -v /dev/input/event*")
                print("    Stop old copies with:  pkill -9 -f kb2pad.py")
                return False
        if not kbd_ok:
            self._release_grabs()
            print("[!] NOT ENABLED: no keyboard available for the hotkeys. Nothing was grabbed.")
            return False
        return True

    def _all_idle(self):
        for d, _ in self.devs.values():
            try:
                if d.active_keys():
                    return False
            except OSError:
                pass
        return True

    def enable(self):
        self.pending_on = False
        if not self._grab_all():
            self.engine.reset()
            return
        self.engine.reset()
        self.engine.last_tick = time.monotonic()
        self.capture_since = time.monotonic()
        self.capturing = True
        mode = "TEST MODE, nothing grabbed" if self.args.no_grab else "keyboard+mouse grabbed"
        print(f"[ON ] {mode}.  Release: Ctrl+Alt+Shift+K, F8, or hold all 3 mouse buttons 1s")

    def disable(self):
        was = self.capturing or self.pending_on
        self.pending_on = False
        self.capturing = False
        self._release_grabs()
        self.engine.reset()
        if was:
            print("[OFF] real keyboard and mouse released")

    def toggle(self):
        if self.capturing or self.pending_on:
            self.disable()
        else:
            self.pending_on = True
            self.pending_since = time.monotonic()
            print("[...] enabling as soon as all keys/buttons are released")

    def resync(self):
        held = set()
        for d, _ in self.devs.values():
            try:
                held.update(d.active_keys())
            except OSError:
                pass
        self.engine.held = held

    # ---- event pump --------------------------------------------------------
    def handle(self, fd):
        d, _ = self.devs[fd]
        try:
            events = list(d.read())
        except BlockingIOError:
            return
        except OSError:
            self.drop(fd)
            return
        now = time.monotonic()

        def ev_time(ev):
            t = ev.sec + ev.usec / 1_000_000.0
            # If the ioctl was unavailable and timestamps are CLOCK_REALTIME,
            # fall back to arrival time rather than mixing clock domains.
            return t if abs(t - now) < 5.0 else now

        def flush_mouse(t, dx, dy):
            t = max(t, self.engine.last_tick)
            self.engine.mouse(dx, dy, t)
            self.engine.tick(t)

        dirty = dropped = False
        mdx = mdy = 0
        pkt_t = None
        for ev in events:
            if ev.type == e.EV_SYN:
                if ev.code == e.SYN_REPORT:
                    # Keep each mouse report's kernel timestamp; several reports
                    # can be batched in one read if the process was delayed.
                    if self.capturing and (mdx or mdy):
                        flush_mouse(pkt_t if pkt_t is not None else now, mdx, mdy)
                    mdx = mdy = 0
                    pkt_t = None
                elif ev.code == e.SYN_DROPPED:
                    dropped = True
                    mdx = mdy = 0
                    pkt_t = None
                continue
            if ev.type == e.EV_KEY:
                evnow = ev_time(ev)
                if self.args.debug_keys and ev.value == 1:
                    nm = e.keys.get(ev.code, ev.code)
                    nm = nm[0] if isinstance(nm, (list, tuple)) else nm
                    print(f"  key {nm}  from {d.name}")
                if ev.value == 1:
                    self.raw_down.add(ev.code)
                elif ev.value == 0:
                    self.raw_down.discard(ev.code)
                if ev.value == 1 and (
                        ev.code == self.toggle_key
                        or (ev.code == CHORD_KEY and CHORD_MODS <= self.raw_down)):
                    self.toggle()
                    continue
                if ev.value == 1 and ev.code == self.quit_key:
                    self.running = False
                    continue
                if self.capturing and ev.value in (0, 1):
                    self.engine.key_event(ev.code, ev.value, evnow)
                    dirty = True
            elif ev.type == e.EV_REL and self.capturing:
                if ev.code in (e.REL_X, e.REL_Y):
                    if pkt_t is None:
                        pkt_t = ev_time(ev)
                    if ev.code == e.REL_X:
                        mdx += ev.value
                    else:
                        mdy += ev.value
                elif ev.code == e.REL_WHEEL:
                    self.engine.wheel(ev.value)
                    dirty = True
        if self.capturing and (mdx or mdy):
            flush_mouse(pkt_t if pkt_t is not None else now, mdx, mdy)
        if self.capturing:
            if dropped:
                self.resync()
                dirty = True
            if dirty:
                self.engine.apply_digital(now)
                self.pad.flush()

    def failsafes(self, now):
        if not self.capturing:
            self.chord_since = None
            return
        if MOUSE_CHORD <= self.engine.held:
            if self.chord_since is None:
                self.chord_since = now
            elif now - self.chord_since > 1.0:
                print("[!] mouse failsafe chord")
                self.disable()
        else:
            self.chord_since = None
        if self.args.auto_release and now - self.capture_since > self.args.auto_release:
            print(f"[!] auto-release after {self.args.auto_release:g}s")
            self.disable()

    def _watchdog(self):
        """Independent thread: if the main loop stalls, give the devices back."""
        while True:
            time.sleep(0.5)
            if self.capturing and time.monotonic() - self.heartbeat > 2.0:
                for fd in list(self.grabbed):
                    try:
                        self.devs[fd][0].ungrab()
                    except Exception:
                        pass
                os._exit(2)

    def run(self):
        self.scan()
        if not self.devs:
            if self.perm_denied:
                sys.exit("No readable input devices. Add yourself to the 'input' group, then log out and in.")
            sys.exit("No physical keyboard/mouse found. Try --list, then --kbd/--mouse.")
        threading.Thread(target=self._watchdog, daemon=True).start()
        print(f"Ready. Press {self.args.toggle_key} (or Ctrl+Alt+Shift+K) to turn capture ON/OFF, "
              f"{self.args.quit_key} to quit.")
        if self.args.start_on:
            self.toggle()
        period = 1.0 / self.args.tick_hz
        next_tick = time.monotonic() + period
        next_scan = time.monotonic() + 2.0
        while self.running:
            now = time.monotonic()
            self.heartbeat = now
            if self.pending_on and (self._all_idle() or now - self.pending_since > 3.0):
                self.enable()
                next_tick = now + period
            if self.capturing:
                timeout = max(0.0, next_tick - now)
                dl = self.engine.next_deadline()
                if dl is not None:
                    timeout = max(0.0, min(now + timeout, dl) - now)
            else:
                timeout = 0.01 if self.pending_on else 0.25
            ready, _, _ = select.select(list(self.devs), [], [], timeout)
            for fd in ready:
                if fd in self.devs:
                    self.handle(fd)
            now = time.monotonic()
            self.failsafes(now)
            if self.capturing:
                dl = self.engine.next_deadline()
                if now >= next_tick or (dl is not None and now >= dl):
                    self.engine.tick(now)
                if now >= next_tick:
                    next_tick += period
                    if next_tick < now:
                        next_tick = now + period
            if now >= next_scan:
                self.scan()
                next_scan = now + 2.0

    def shutdown(self):
        try:
            self.disable()
        finally:
            for d, _ in list(self.devs.values()):
                try:
                    d.close()
                except OSError:
                    pass
            self.pad.close()


def list_all():
    for p in list_devices():
        try:
            d = InputDevice(p)
        except OSError as ex:
            print(f"{p}: {ex}")
            continue
        r = classify(d)
        print(f"{p:22} {d.name:45} {'+'.join(sorted(r)) or '- (ignored)'}")




_lock_file = None


def acquire_lock():
    global _lock_file
    path = os.path.join(os.environ.get("XDG_RUNTIME_DIR", "/tmp"), "kb2pad.lock")
    _lock_file = open(path, "w")
    try:
        fcntl.flock(_lock_file, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        sys.exit("kb2pad is already running (maybe suspended in the background).\n"
                 "Stop it first:  pkill -9 -f kb2pad.py")
    _lock_file.write(str(os.getpid()))
    _lock_file.flush()


def run(args):
    if args.list:
        list_all()
        return
    acquire_lock()
    try:
        os.nice(-5)
    except OSError:
        pass
    try:
        app = App(args)
    except OSError as ex:
        sys.exit(f"Cannot create virtual controller: {ex}\n"
                 "Run: sudo modprobe uinput  and fix /dev/uinput permissions.")

    def stop(*_):
        app.running = False

    for s in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP, signal.SIGQUIT):
        signal.signal(s, stop)
    signal.signal(signal.SIGTSTP, signal.SIG_IGN)   # a suspended process would keep the grabs
    try:
        app.run()
    finally:
        app.shutdown()
        print("bye")

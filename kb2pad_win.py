"""Windows backend: low-level input hooks + Raw Input mouse deltas + ViGEmBus.

Physical keyboard/mouse events are suppressed while capture is on (unless
--no-grab is used). Mouse movement comes from Raw Input so it is in raw mouse
counts, not accelerated cursor coordinates. The virtual pad is an Xbox 360
controller provided by the ViGEmBus driver through the vgamepad package.
"""
import ctypes
import ctypes.wintypes as wt
import os
import queue
import sys
import tempfile
import threading
import time

from kb2pad_core import (
    CHORD_KEY, CHORD_MODS, MOUSE_CHORD, Engine, e,
)

WINFUNCTYPE = getattr(ctypes, "WINFUNCTYPE", ctypes.CFUNCTYPE)
LRESULT = ctypes.c_ssize_t

# ---- Win32 constants -------------------------------------------------------
WH_KEYBOARD_LL = 13
WH_MOUSE_LL = 14
HC_ACTION = 0
WM_KEYDOWN = 0x0100
WM_KEYUP = 0x0101
WM_SYSKEYDOWN = 0x0104
WM_SYSKEYUP = 0x0105
WM_MOUSEMOVE = 0x0200
WM_LBUTTONDOWN, WM_LBUTTONUP = 0x0201, 0x0202
WM_RBUTTONDOWN, WM_RBUTTONUP = 0x0204, 0x0205
WM_MBUTTONDOWN, WM_MBUTTONUP = 0x0207, 0x0208
WM_MOUSEWHEEL = 0x020A
WM_XBUTTONDOWN, WM_XBUTTONUP = 0x020B, 0x020C
WM_INPUT = 0x00FF
WM_QUIT = 0x0012
RID_INPUT = 0x10000003
RIDEV_INPUTSINK = 0x00000100
RIM_TYPEMOUSE = 0
LLKHF_INJECTED = 0x10
LLMHF_INJECTED = 0x01
MOUSE_MOVE_ABSOLUTE = 0x01
XBUTTON1 = 0x0001
XBUTTON2 = 0x0002
ERROR_CLASS_ALREADY_EXISTS = 1410
HWND_MESSAGE = -3

# Windows virtual-key code -> shared evdev-style code.
VK_TO_KEY = {
    0x08: e.KEY_BACKSPACE,
    0x09: e.KEY_TAB,
    0x0D: e.KEY_ENTER,
    0x1B: e.KEY_ESC,
    0x20: e.KEY_SPACE,
    0x25: e.KEY_LEFT,
    0x26: e.KEY_UP,
    0x27: e.KEY_RIGHT,
    0x28: e.KEY_DOWN,
    0x10: e.KEY_LEFTSHIFT,
    0xA0: e.KEY_LEFTSHIFT,
    0xA1: e.KEY_RIGHTSHIFT,
    0x11: e.KEY_LEFTCTRL,
    0xA2: e.KEY_LEFTCTRL,
    0x12: e.KEY_LEFTALT,
    0xA4: e.KEY_LEFTALT,
    0x31: e.KEY_1,
    0x32: e.KEY_2,
    0x41: e.KEY_A,
    0x43: e.KEY_C,
    0x44: e.KEY_D,
    0x45: e.KEY_E,
    0x46: e.KEY_F,
    0x4B: e.KEY_K,
    0x51: e.KEY_Q,
    0x52: e.KEY_R,
    0x53: e.KEY_S,
    0x57: e.KEY_W,
}
for _i in range(12):
    VK_TO_KEY[0x70 + _i] = getattr(e, f"KEY_F{_i + 1}")
VK_TO_KEY[0x13] = e.KEY_PAUSE


# ---- Win32 structures/prototypes (safe to import on any OS for tests) ------
class KBDLLHOOKSTRUCT(ctypes.Structure):
    _fields_ = [
        ("vkCode", wt.DWORD),
        ("scanCode", wt.DWORD),
        ("flags", wt.DWORD),
        ("time", wt.DWORD),
        ("dwExtraInfo", ctypes.c_size_t),
    ]


class MSLLHOOKSTRUCT(ctypes.Structure):
    _fields_ = [
        ("pt", wt.POINT),
        ("mouseData", wt.DWORD),
        ("flags", wt.DWORD),
        ("time", wt.DWORD),
        ("dwExtraInfo", ctypes.c_size_t),
    ]


class RAWINPUTDEVICE(ctypes.Structure):
    _fields_ = [
        ("usUsagePage", wt.USHORT),
        ("usUsage", wt.USHORT),
        ("dwFlags", wt.DWORD),
        ("hwndTarget", wt.HWND),
    ]


class RAWINPUTHEADER(ctypes.Structure):
    _fields_ = [
        ("dwType", wt.DWORD),
        ("dwSize", wt.DWORD),
        ("hDevice", wt.HANDLE),
        ("wParam", wt.WPARAM),
    ]


class _RAWMOUSE_BUTTONS(ctypes.Union):
    _fields_ = [
        ("ulButtons", wt.ULONG),
        ("usButtonFlags", wt.USHORT),
        ("usButtonData", wt.USHORT),
    ]


class RAWMOUSE(ctypes.Structure):
    _fields_ = [
        ("usFlags", wt.USHORT),
        ("u", _RAWMOUSE_BUTTONS),
        ("ulRawButtons", wt.ULONG),
        ("lLastX", wt.LONG),
        ("lLastY", wt.LONG),
        ("ulExtraInformation", wt.ULONG),
    ]


class RAWINPUT(ctypes.Structure):
    _fields_ = [("header", RAWINPUTHEADER), ("mouse", RAWMOUSE)]


class WNDCLASSEXW(ctypes.Structure):
    _fields_ = [
        ("cbSize", wt.UINT),
        ("style", wt.UINT),
        ("lpfnWndProc", WINFUNCTYPE(LRESULT, wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM)),
        ("cbClsExtra", ctypes.c_int),
        ("cbWndExtra", ctypes.c_int),
        ("hInstance", wt.HINSTANCE),
        ("hIcon", wt.HANDLE),
        ("hCursor", wt.HANDLE),
        ("hbrBackground", wt.HANDLE),
        ("lpszMenuName", wt.LPCWSTR),
        ("lpszClassName", wt.LPCWSTR),
        ("hIconSm", wt.HANDLE),
    ]


HOOKPROC = WINFUNCTYPE(LRESULT, ctypes.c_int, wt.WPARAM, wt.LPARAM)
WNDPROC = WINFUNCTYPE(LRESULT, wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM)


def _signed_high_word(value):
    v = (int(value) >> 16) & 0xFFFF
    return v - 0x10000 if v & 0x8000 else v


# ---- Virtual pad -----------------------------------------------------------
class WindowsPad:
    """Virtual Xbox 360 pad backed by ViGEmBus/vgamepad."""

    def __init__(self, vg_module=None):
        if vg_module is None:
            try:
                import vgamepad as vg_module
            except ModuleNotFoundError as ex:
                raise RuntimeError(
                    "The vgamepad package is missing. Reinstall kb2pad or run: pip install vgamepad"
                ) from ex
            except Exception as ex:
                raise RuntimeError(
                    "Cannot connect to ViGEmBus. Install the ViGEmBus driver "
                    "(run the bundled ViGEmBusSetup_x64.msi, or get it from "
                    "https://github.com/nefarius/ViGEmBus/releases), then retry. "
                    f"Details: {ex}"
                ) from ex
        self.vg = vg_module
        try:
            self.gamepad = self.vg.VX360Gamepad()
        except Exception as ex:
            raise RuntimeError(
                "Cannot connect to ViGEmBus. Install the ViGEmBus driver "
                "(run the bundled ViGEmBusSetup_x64.msi, or get it from "
                "https://github.com/nefarius/ViGEmBus/releases), then retry. "
                f"Details: {ex}"
            ) from ex
        b = self.vg.XUSB_BUTTON
        self.button_map = {
            e.BTN_A: b.XUSB_GAMEPAD_A,
            e.BTN_B: b.XUSB_GAMEPAD_B,
            e.BTN_X: b.XUSB_GAMEPAD_X,
            e.BTN_Y: b.XUSB_GAMEPAD_Y,
            e.BTN_TL: b.XUSB_GAMEPAD_LEFT_SHOULDER,
            e.BTN_TR: b.XUSB_GAMEPAD_RIGHT_SHOULDER,
            e.BTN_SELECT: b.XUSB_GAMEPAD_BACK,
            e.BTN_START: b.XUSB_GAMEPAD_START,
            e.BTN_MODE: b.XUSB_GAMEPAD_GUIDE,
            e.BTN_THUMBL: b.XUSB_GAMEPAD_LEFT_THUMB,
            e.BTN_THUMBR: b.XUSB_GAMEPAD_RIGHT_THUMB,
        }
        self.dpad_map = {
            "up": b.XUSB_GAMEPAD_DPAD_UP,
            "down": b.XUSB_GAMEPAD_DPAD_DOWN,
            "left": b.XUSB_GAMEPAD_DPAD_LEFT,
            "right": b.XUSB_GAMEPAD_DPAD_RIGHT,
        }
        self.all_buttons = list(self.button_map.values()) + list(self.dpad_map.values())
        self.cur = {}
        self.applied_buttons = {}
        self.applied_axes = {}
        self.dirty = False

    def set(self, etype, code, value):
        key = (etype, code)
        if self.cur.get(key, 0) != value:
            self.cur[key] = value
            self.dirty = True

    def _desired_buttons(self):
        out = {btn: False for btn in self.all_buttons}
        for code, btn in self.button_map.items():
            out[btn] = bool(self.cur.get((e.EV_KEY, code), 0))
        hx = int(self.cur.get((e.EV_ABS, e.ABS_HAT0X), 0))
        hy = int(self.cur.get((e.EV_ABS, e.ABS_HAT0Y), 0))
        if hx < 0:
            out[self.dpad_map["left"]] = True
        elif hx > 0:
            out[self.dpad_map["right"]] = True
        if hy < 0:
            out[self.dpad_map["up"]] = True
        elif hy > 0:
            out[self.dpad_map["down"]] = True
        return out

    def flush(self):
        if not self.dirty:
            return
        self.dirty = False
        gp = self.gamepad
        desired_buttons = self._desired_buttons()
        for btn, on in desired_buttons.items():
            if self.applied_buttons.get(btn, False) != on:
                if on:
                    gp.press_button(button=btn)
                else:
                    gp.release_button(button=btn)
                self.applied_buttons[btn] = on

        axes = {
            "lx": int(self.cur.get((e.EV_ABS, e.ABS_X), 0)),
            "ly": int(self.cur.get((e.EV_ABS, e.ABS_Y), 0)),
            "rx": int(self.cur.get((e.EV_ABS, e.ABS_RX), 0)),
            "ry": int(self.cur.get((e.EV_ABS, e.ABS_RY), 0)),
            "lt": max(0, min(255, int(self.cur.get((e.EV_ABS, e.ABS_Z), 0)))),
            "rt": max(0, min(255, int(self.cur.get((e.EV_ABS, e.ABS_RZ), 0)))),
        }
        if any(self.applied_axes.get(k) != v for k, v in axes.items()):
            gp.left_joystick(x_value=axes["lx"], y_value=axes["ly"])
            gp.right_joystick(x_value=axes["rx"], y_value=axes["ry"])
            gp.left_trigger(value=axes["lt"])
            gp.right_trigger(value=axes["rt"])
            self.applied_axes = axes
        gp.update()

    def neutral(self):
        self.cur.clear()
        self.dirty = False
        self.applied_buttons = {btn: False for btn in self.all_buttons}
        self.applied_axes = {"lx": 0, "ly": 0, "rx": 0, "ry": 0, "lt": 0, "rt": 0}
        try:
            self.gamepad.reset()
            self.gamepad.update()
        except Exception:
            pass

    def close(self):
        try:
            self.neutral()
        finally:
            self.gamepad = None


# ---- Windows input capture thread -----------------------------------------
class WindowsInput:
    """Owns a hidden window/message loop, raw mouse input, and LL hooks."""

    def __init__(self):
        self.events = queue.Queue()
        self.active = threading.Event()       # capturing (queue input for pad)
        self.suppress = threading.Event()     # suppress physical input (not --no-grab)
        self._stop = threading.Event()
        self._ready = threading.Event()
        self.error = None
        self._thread = None
        self._thread_id = 0
        self._hwnd = None
        self._hinst = None
        self._kbd_hook = None
        self._mouse_hook = None
        self._kbd_proc = HOOKPROC(self._keyboard_hook)
        self._mouse_proc = HOOKPROC(self._mouse_hook)
        self._wnd_proc = WNDPROC(self._window_proc)
        self._user32 = None
        self._kernel32 = None

    def start(self):
        self._thread = threading.Thread(target=self._thread_main, name="kb2pad-input", daemon=True)
        self._thread.start()
        if not self._ready.wait(5.0):
            raise RuntimeError("Windows input thread did not start")
        if self.error:
            raise RuntimeError(self.error)

    def stop(self):
        self._stop.set()
        self.active.clear()
        self.suppress.clear()
        if self._thread_id:
            try:
                self._user32.PostThreadMessageW(self._thread_id, WM_QUIT, 0, 0)
            except Exception:
                pass
        if self._thread is not None:
            self._thread.join(timeout=2.0)

    def _load_api(self):
        from ctypes import wintypes as w
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        user32.SetWindowsHookExW.argtypes = [ctypes.c_int, HOOKPROC, w.HINSTANCE, w.DWORD]
        user32.SetWindowsHookExW.restype = w.HHOOK
        user32.UnhookWindowsHookEx.argtypes = [w.HHOOK]
        user32.UnhookWindowsHookEx.restype = w.BOOL
        user32.CallNextHookEx.argtypes = [w.HHOOK, ctypes.c_int, w.WPARAM, w.LPARAM]
        user32.CallNextHookEx.restype = LRESULT
        user32.RegisterClassExW.argtypes = [ctypes.POINTER(WNDCLASSEXW)]
        user32.RegisterClassExW.restype = w.ATOM
        user32.CreateWindowExW.argtypes = [
            w.DWORD, w.LPCWSTR, w.LPCWSTR, w.DWORD, ctypes.c_int, ctypes.c_int,
            ctypes.c_int, ctypes.c_int, w.HWND, w.HMENU, w.HINSTANCE, w.LPVOID,
        ]
        user32.CreateWindowExW.restype = w.HWND
        user32.DefWindowProcW.argtypes = [w.HWND, w.UINT, w.WPARAM, w.LPARAM]
        user32.DefWindowProcW.restype = LRESULT
        user32.GetMessageW.argtypes = [ctypes.POINTER(w.MSG), w.HWND, w.UINT, w.UINT]
        user32.GetMessageW.restype = w.BOOL
        user32.TranslateMessage.argtypes = [ctypes.POINTER(w.MSG)]
        user32.TranslateMessage.restype = w.BOOL
        user32.DispatchMessageW.argtypes = [ctypes.POINTER(w.MSG)]
        user32.DispatchMessageW.restype = LRESULT
        user32.PostThreadMessageW.argtypes = [w.DWORD, w.UINT, w.WPARAM, w.LPARAM]
        user32.PostThreadMessageW.restype = w.BOOL
        user32.RegisterRawInputDevices.argtypes = [
            ctypes.POINTER(RAWINPUTDEVICE), w.UINT, w.UINT,
        ]
        user32.RegisterRawInputDevices.restype = w.BOOL
        user32.GetRawInputData.argtypes = [
            w.HANDLE, w.UINT, w.LPVOID, ctypes.POINTER(w.UINT), w.UINT,
        ]
        user32.GetRawInputData.restype = w.UINT
        user32.DestroyWindow.argtypes = [w.HWND]
        user32.DestroyWindow.restype = w.BOOL
        user32.UnregisterClassW.argtypes = [w.LPCWSTR, w.HINSTANCE]
        user32.UnregisterClassW.restype = w.BOOL
        kernel32.GetModuleHandleW.argtypes = [w.LPCWSTR]
        kernel32.GetModuleHandleW.restype = w.HMODULE
        kernel32.GetCurrentThreadId.argtypes = []
        kernel32.GetCurrentThreadId.restype = w.DWORD
        self._user32 = user32
        self._kernel32 = kernel32

    def _thread_main(self):
        try:
            self._load_api()
            user32 = self._user32
            kernel32 = self._kernel32
            self._thread_id = int(kernel32.GetCurrentThreadId())
            self._hinst = kernel32.GetModuleHandleW(None)
            class_name = f"kb2padRawInput_{os.getpid()}_{self._thread_id}"
            wc = WNDCLASSEXW()
            wc.cbSize = ctypes.sizeof(WNDCLASSEXW)
            wc.lpfnWndProc = self._wnd_proc
            wc.hInstance = self._hinst
            wc.lpszClassName = class_name
            atom = user32.RegisterClassExW(ctypes.byref(wc))
            if not atom:
                err = ctypes.get_last_error()
                if err != ERROR_CLASS_ALREADY_EXISTS:
                    raise ctypes.WinError(err)
            self._hwnd = user32.CreateWindowExW(
                0, class_name, "kb2pad input", 0, 0, 0, 0, 0,
                None, None, self._hinst, None,
            )
            if not self._hwnd:
                raise ctypes.WinError(ctypes.get_last_error())
            rid = RAWINPUTDEVICE()
            rid.usUsagePage = 0x01
            rid.usUsage = 0x02  # mouse
            rid.dwFlags = RIDEV_INPUTSINK
            rid.hwndTarget = self._hwnd
            if not user32.RegisterRawInputDevices(ctypes.byref(rid), 1, ctypes.sizeof(rid)):
                raise ctypes.WinError(ctypes.get_last_error())
            self._kbd_hook = user32.SetWindowsHookExW(
                WH_KEYBOARD_LL, self._kbd_proc, self._hinst, 0)
            if not self._kbd_hook:
                raise ctypes.WinError(ctypes.get_last_error())
            self._mouse_hook = user32.SetWindowsHookExW(
                WH_MOUSE_LL, self._mouse_proc, self._hinst, 0)
            if not self._mouse_hook:
                raise ctypes.WinError(ctypes.get_last_error())
        except Exception as ex:
            self.error = f"Windows input setup failed: {ex}"
            self._ready.set()
            return
        self._ready.set()
        msg = wt.MSG()
        try:
            while not self._stop.is_set():
                r = self._user32.GetMessageW(ctypes.byref(msg), None, 0, 0)
                if r <= 0:
                    break
                self._user32.TranslateMessage(ctypes.byref(msg))
                self._user32.DispatchMessageW(ctypes.byref(msg))
        finally:
            if self._mouse_hook:
                self._user32.UnhookWindowsHookEx(self._mouse_hook)
            if self._kbd_hook:
                self._user32.UnhookWindowsHookEx(self._kbd_hook)
            if self._hwnd:
                self._user32.DestroyWindow(self._hwnd)

    def _keyboard_hook(self, code, wparam, lparam):
        try:
            if code == HC_ACTION and wparam in (WM_KEYDOWN, WM_KEYUP, WM_SYSKEYDOWN, WM_SYSKEYUP):
                kb = ctypes.cast(lparam, ctypes.POINTER(KBDLLHOOKSTRUCT)).contents
                if not (kb.flags & LLKHF_INJECTED):
                    down = wparam in (WM_KEYDOWN, WM_SYSKEYDOWN)
                    key = VK_TO_KEY.get(kb.vkCode)
                    if key is not None:
                        self.events.put(("key", time.monotonic(), key, 1 if down else 0))
                    if self.suppress.is_set():
                        return 1
        except Exception:
            pass
        return self._user32.CallNextHookEx(None, code, wparam, lparam)

    def _mouse_hook(self, code, wparam, lparam):
        try:
            if code == HC_ACTION:
                ms = ctypes.cast(lparam, ctypes.POINTER(MSLLHOOKSTRUCT)).contents
                if not (ms.flags & LLMHF_INJECTED):
                    t = time.monotonic()
                    if wparam in (WM_LBUTTONDOWN, WM_LBUTTONUP, WM_RBUTTONDOWN,
                                  WM_RBUTTONUP, WM_MBUTTONDOWN, WM_MBUTTONUP,
                                  WM_XBUTTONDOWN, WM_XBUTTONUP):
                        down = wparam in (WM_LBUTTONDOWN, WM_RBUTTONDOWN,
                                          WM_MBUTTONDOWN, WM_XBUTTONDOWN)
                        btn = None
                        if wparam in (WM_LBUTTONDOWN, WM_LBUTTONUP):
                            btn = e.BTN_LEFT
                        elif wparam in (WM_RBUTTONDOWN, WM_RBUTTONUP):
                            btn = e.BTN_RIGHT
                        elif wparam in (WM_MBUTTONDOWN, WM_MBUTTONUP):
                            btn = e.BTN_MIDDLE
                        else:
                            xbtn = _signed_high_word(ms.mouseData)
                            btn = e.BTN_SIDE if xbtn == XBUTTON1 else e.BTN_EXTRA
                        if btn is not None:
                            self.events.put(("key", t, btn, 1 if down else 0))
                    elif wparam == WM_MOUSEWHEEL:
                        delta = _signed_high_word(ms.mouseData)
                        steps = int(delta / 120.0)
                        if steps == 0 and delta:
                            steps = 1 if delta > 0 else -1
                        if steps and self.active.is_set():
                            self.events.put(("wheel", t, steps))
                    if self.suppress.is_set():
                        return 1
        except Exception:
            pass
        return self._user32.CallNextHookEx(None, code, wparam, lparam)

    def _window_proc(self, hwnd, msg, wparam, lparam):
        if msg == WM_INPUT:
            try:
                self._handle_raw_input(lparam)
            except Exception:
                pass
        return self._user32.DefWindowProcW(hwnd, msg, wparam, lparam)

    def _handle_raw_input(self, hraw):
        size = wt.UINT(0)
        hdr_size = ctypes.sizeof(RAWINPUTHEADER)
        if self._user32.GetRawInputData(hraw, RID_INPUT, None, ctypes.byref(size), hdr_size) == 0xFFFFFFFF:
            return
        if size.value < ctypes.sizeof(RAWINPUT):
            return
        buf = ctypes.create_string_buffer(size.value)
        got = self._user32.GetRawInputData(
            hraw, RID_INPUT, ctypes.cast(buf, wt.LPVOID), ctypes.byref(size), hdr_size)
        if got == 0xFFFFFFFF or got == 0:
            return
        raw = ctypes.cast(buf, ctypes.POINTER(RAWINPUT)).contents
        if raw.header.dwType != RIM_TYPEMOUSE:
            return
        m = raw.mouse
        if (m.usFlags & MOUSE_MOVE_ABSOLUTE) or not self.active.is_set():
            return
        dx, dy = int(m.lLastX), int(m.lLastY)
        if dx or dy:
            self.events.put(("move", time.monotonic(), dx, dy))


# ---- Application -----------------------------------------------------------
class WindowsApp:
    def __init__(self, args, pad=None):
        self.args = args
        self.pad = pad if pad is not None else WindowsPad()
        self.engine = Engine(args, self.pad)
        self.input = WindowsInput()
        self.raw_down = set()
        self.capturing = False
        self.pending_on = False
        self.pending_since = 0.0
        self.capture_since = 0.0
        self.chord_since = None
        self.heartbeat = time.monotonic()
        self.running = True
        self.toggle_key = e.ecodes[args.toggle_key]
        self.quit_key = e.ecodes[args.quit_key]

    def _all_idle(self):
        return not self.raw_down

    def enable(self):
        self.pending_on = False
        self.engine.reset()
        self.engine.last_tick = time.monotonic()
        self.capture_since = time.monotonic()
        if not self.args.no_grab:
            self.input.suppress.set()
        self.input.active.set()
        self.capturing = True
        mode = ("TEST MODE, physical input NOT suppressed"
                if self.args.no_grab else "keyboard+mouse captured")
        print(f"[ON ] {mode}.  Release: Ctrl+Alt+Shift+K, F8, or hold all 3 mouse buttons 1s")

    def disable(self):
        was = self.capturing or self.pending_on
        self.pending_on = False
        self.capturing = False
        self.input.active.clear()
        self.input.suppress.clear()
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

    def handle_event(self, ev):
        kind = ev[0]
        if kind == "move":
            if self.capturing:
                t = max(ev[1], self.engine.last_tick)
                self.engine.mouse(ev[2], ev[3], t)
                self.engine.tick(t)
            return
        if kind == "wheel":
            if self.capturing:
                self.engine.wheel(ev[2])
                self.engine.apply_digital(time.monotonic())
                self.pad.flush()
            return
        if kind != "key":
            return
        _, t, code, value = ev
        if self.args.debug_keys and value == 1:
            name = next((n for n, c in e.ecodes.items() if c == code), str(code))
            print(f"  key {name}")
        if value == 1:
            self.raw_down.add(code)
        elif value == 0:
            self.raw_down.discard(code)
        if value == 1 and (
                code == self.toggle_key
                or (code == CHORD_KEY and CHORD_MODS <= self.raw_down)):
            self.toggle()
            return
        if value == 1 and code == self.quit_key:
            self.running = False
            return
        if self.capturing and value in (0, 1):
            self.engine.key_event(code, value, t)
            self.engine.apply_digital(time.monotonic())
            self.pad.flush()

    def _watchdog(self):
        while True:
            time.sleep(0.5)
            if self.capturing and time.monotonic() - self.heartbeat > 2.0:
                os._exit(2)

    def run(self):
        self.input.start()
        threading.Thread(target=self._watchdog, daemon=True).start()
        print(f"Ready. Press {self.args.toggle_key} (or Ctrl+Alt+Shift+K) to turn capture ON/OFF, "
              f"{self.args.quit_key} to quit.")
        if self.args.start_on:
            self.toggle()
        period = 1.0 / self.args.tick_hz
        next_tick = time.monotonic() + period
        try:
            while self.running:
                now = time.monotonic()
                self.heartbeat = now
                if self.pending_on and self._all_idle():
                    self.enable()
                    next_tick = now + period
                if self.capturing:
                    timeout = max(0.0, next_tick - now)
                    dl = self.engine.next_deadline()
                    if dl is not None:
                        timeout = max(0.0, min(now + timeout, dl) - now)
                else:
                    timeout = 0.01 if self.pending_on else 0.25
                try:
                    first = self.input.events.get(timeout=timeout)
                except queue.Empty:
                    first = None
                if first is not None:
                    self.handle_event(first)
                    while self.running:
                        try:
                            self.handle_event(self.input.events.get_nowait())
                        except queue.Empty:
                            break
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
        finally:
            self.input.stop()
            self.disable()
            self.pad.close()

    def shutdown(self):
        self.running = False


_lock_file = None


def acquire_lock():
    global _lock_file
    import msvcrt
    path = os.path.join(tempfile.gettempdir(), "kb2pad.lock")
    _lock_file = open(path, "w")
    _lock_file.write(str(os.getpid()))
    _lock_file.flush()
    _lock_file.seek(0)
    try:
        msvcrt.locking(_lock_file.fileno(), msvcrt.LK_NBLCK, 1)
    except OSError:
        sys.exit("kb2pad is already running (maybe suspended in the background).\n"
                 "Stop it first from Task Manager, or run: taskkill /F /IM kb2pad.exe")


def _list_windows():
    try:
        import vgamepad  # noqa: F401
        print("vgamepad: installed")
    except Exception as ex:
        print(f"vgamepad: NOT installed ({ex})")
    print("Input: global Windows keyboard/mouse hooks + Raw Input (no device paths needed)")


def run(args):
    if args.list:
        _list_windows()
        return
    if args.kbd or args.mouse:
        print("[i] --kbd/--mouse are Linux-only; Windows capture uses all physical keyboards and mice")
    acquire_lock()
    try:
        pad = WindowsPad()
    except Exception as ex:
        sys.exit(str(ex))
    try:
        app = WindowsApp(args, pad)
        app.run()
        print("bye")
    except RuntimeError as ex:
        try:
            pad.close()
        except Exception:
            pass
        sys.exit(str(ex))

"""Middle-click (press the scroll wheel) on a patient in Raintree to add that patient to the queue.
Or (update 69): click the patient's name (or their note) and press the ` key (top left, under Esc).

This file only watches the mouse. It never blocks or changes a click (Raintree still receives it),
needs no extra install and no administrator rights (it uses a standard Windows mouse hook through
ctypes), and does nothing for clicks outside Raintree, so middle-clicking a browser tab is untouched.

The Autopilot window starts a MouseCue and, each time it fires, reads the name at that spot.
"""
import os
import queue
import re
import sys
import threading
import time

# ---------------------------------------------------------------- pure logic (tested on any computer)

ALL_BUTTONS = ("middle",)   # only the middle button (scroll wheel). Side buttons are never touched.
WM_MBUTTONDOWN, WM_MBUTTONUP = 0x0207, 0x0208


def parse_buttons(setting=None):
    """The buttons that cue a patient. Always just the middle button: anything else in an old setting
    (such as a side button) is ignored, so those buttons keep their own jobs."""
    return {"middle"}


def button_of(wparam, mouse_data=0):
    """Windows mouse message -> ('middle', is_down), or None for every other button and message
    (left, right and the side buttons included)."""
    if wparam == WM_MBUTTONDOWN:
        return "middle", True
    if wparam == WM_MBUTTONUP:
        return "middle", False
    return None


# ---- update 69: click a name, then press ` (the key under Esc)
VK_BACKTICK = 0xC0                       # the ` ~ key on a US keyboard
WM_KEYDOWN, WM_KEYUP, WM_SYSKEYDOWN, WM_SYSKEYUP = 0x0100, 0x0101, 0x0104, 0x0105
WM_LBUTTONDOWN = 0x0201
LLKHF_INJECTED = 0x10
CLICK_FRESH_SECONDS = 20                 # the ` uses your last click in Raintree if it was this recent


def key_decision(vk, msg, injected, modifiers_down, raintree_in_front):
    """What to do with one key event: 'cue' (queue the patient and keep the ` out of Raintree),
    'swallow' (the ` being let go: keep that out too), or None (pass it on untouched).
    Only a plain ` typed by you while Raintree is in front counts: Shift+` (~), Ctrl/Alt+`, Autopilot's own
    typing and every other key and program are left alone."""
    if vk != VK_BACKTICK or injected or modifiers_down or not raintree_in_front:
        return None
    if msg in (WM_KEYDOWN, WM_SYSKEYDOWN):
        return "cue"
    if msg in (WM_KEYUP, WM_SYSKEYUP):
        return "swallow"
    return None


def cue_point(last_click, now, cursor):
    """Where the ` points: your last click in Raintree if recent, otherwise where the pointer is now."""
    if last_click and now - last_click[2] <= CLICK_FRESH_SECONDS:
        return last_click[0], last_click[1]
    return cursor


def exe_basename(path):
    return os.path.basename(str(path or "").replace("\\", "/")).lower()


def is_raintree(exe, title, want_exe="", title_rx="raintree"):
    """Is the window under the pointer Raintree? By its program file once Autopilot has learned it,
    otherwise by its title."""
    if want_exe:
        return exe_basename(exe) == exe_basename(want_exe)
    try:
        return bool(re.search(title_rx or "raintree", title or "", re.I))
    except re.error:
        return "raintree" in (title or "").lower()


class MouseCue:
    """Calls on_cue(x, y) when the middle mouse button is pressed over Raintree.

    target() -> (want_exe, title_rx) is asked each time, so a program Autopilot learns later is picked up.
    where(x, y) -> (exe, title) of the top-level window at that screen point (Windows version below)."""

    def __init__(self, on_cue, buttons=None, target=lambda: ("", "raintree"), where=None,
                 enabled=lambda: True, debounce=0.5, clock=time.monotonic, on_event=None):
        self.on_cue = on_cue
        self.on_event = on_event  # told about every middle-click: what window it was over and whether it counted
        self.buttons = parse_buttons(buttons)
        self.target, self.enabled, self.debounce, self.clock = target, enabled, debounce, clock
        self.where = where or window_at_point
        self._last = -1e9
        self._q = queue.Queue()
        self._tid = None
        self._hook = None
        self._thread = None
        self._worker = None
        self.error = ""
        self.keys = True            # update 69: click + ` also cues
        self._last_click = None     # (x, y, time) of your last left click
        self._fg_cache = {}         # foreground window -> is it Raintree (asked once per window)
        self._key_held = False

    # -- decision (called on a helper thread, never inside the Windows hook itself)
    def _emit(self, **info):
        if self.on_event:
            try:
                self.on_event(info)
            except Exception:
                pass

    def consume(self, kind, x, y):
        """True if this press was a cue (and on_cue was called)."""
        if (kind not in self.buttons and kind != "key") or not self.enabled():
            return False
        now = self.clock()
        if now - self._last < self.debounce:
            return False
        try:
            exe, title = self.where(x, y)
            want_exe, title_rx = self.target()
        except Exception as e:
            self._emit(reason="lookup_failed", x=x, y=y, detail=str(e)[:100])
            return False
        matched = is_raintree(exe, title, want_exe, title_rx)
        info = dict(kind=kind, x=x, y=y, exe=exe_basename(exe), title=(title or "")[:40], want_exe=exe_basename(want_exe),
                    title_rx=title_rx, matched=matched)
        if not matched:
            self._emit(reason="not_raintree", **info)
            return False
        self._last = now
        self._emit(reason="matched", **info)
        self.on_cue(x, y)
        return True

    def _consume_loop(self):
        while True:
            item = self._q.get()
            if item is None:
                return
            try:
                self.consume(*item)
            except Exception:
                pass

    # -- Windows hook
    def start(self):
        """Returns (ok, message)."""
        if sys.platform != "win32":
            return False, "The mouse cue works on Windows only."
        if self._thread:
            return True, "already running"
        ready = threading.Event()
        self._worker = threading.Thread(target=self._consume_loop, daemon=True)
        self._worker.start()
        self._thread = threading.Thread(target=self._run_hook, args=(ready,), daemon=True)
        self._thread.start()
        ready.wait(5)
        if self.error:
            return False, self.error
        return True, "listening"

    def _run_hook(self, ready):
        import ctypes
        from ctypes import wintypes
        user32, kernel32 = ctypes.windll.user32, ctypes.windll.kernel32
        LRESULT = ctypes.c_ssize_t

        class POINT(ctypes.Structure):
            _fields_ = [("x", ctypes.c_long), ("y", ctypes.c_long)]

        class MSLLHOOKSTRUCT(ctypes.Structure):
            _fields_ = [("pt", POINT), ("mouseData", wintypes.DWORD), ("flags", wintypes.DWORD),
                        ("time", wintypes.DWORD), ("dwExtraInfo", ctypes.c_size_t)]

        HOOKPROC = ctypes.WINFUNCTYPE(LRESULT, ctypes.c_int, ctypes.c_size_t, ctypes.c_ssize_t)
        user32.CallNextHookEx.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_size_t, ctypes.c_ssize_t]
        user32.CallNextHookEx.restype = LRESULT
        user32.SetWindowsHookExW.argtypes = [ctypes.c_int, HOOKPROC, wintypes.HINSTANCE, wintypes.DWORD]
        user32.SetWindowsHookExW.restype = ctypes.c_void_p
        user32.GetPhysicalCursorPos.argtypes = [ctypes.POINTER(POINT)]
        kernel32.GetModuleHandleW.argtypes = [wintypes.LPCWSTR]
        kernel32.GetModuleHandleW.restype = wintypes.HMODULE  # a full-size handle on 64-bit Windows

        def proc(n_code, w_param, l_param):
            # Must return fast: only note which button was pressed and where, and pass the click on untouched.
            try:
                if n_code == 0:
                    info = ctypes.cast(l_param, ctypes.POINTER(MSLLHOOKSTRUCT)).contents
                    if w_param == WM_LBUTTONDOWN and not (info.flags & 0x01):   # your click (not Autopilot's)
                        cp = POINT()
                        user32.GetPhysicalCursorPos(ctypes.byref(cp))   # real pixels, as for the middle-click
                        self._last_click = (cp.x, cp.y, self.clock())
                    b = button_of(w_param, info.mouseData)
                    if b and b[1] and b[0] in self.buttons:
                        pt = POINT()
                        user32.GetPhysicalCursorPos(ctypes.byref(pt))  # real pixels, whatever the display scaling
                        self._q.put_nowait((b[0], pt.x, pt.y))
            except Exception:
                pass
            return user32.CallNextHookEx(None, n_code, w_param, l_param)

        self._proc = HOOKPROC(proc)  # keep a reference so it isn't garbage collected
        self._tid = kernel32.GetCurrentThreadId()
        self._hook = user32.SetWindowsHookExW(14, self._proc, kernel32.GetModuleHandleW(None), 0)  # WH_MOUSE_LL

        # ---- update 69: the ` key
        class KBDLLHOOKSTRUCT(ctypes.Structure):
            _fields_ = [("vkCode", wintypes.DWORD), ("scanCode", wintypes.DWORD), ("flags", wintypes.DWORD),
                        ("time", wintypes.DWORD), ("dwExtraInfo", ctypes.c_size_t)]

        user32.GetForegroundWindow.restype = wintypes.HWND
        user32.GetAsyncKeyState.restype = ctypes.c_short

        def raintree_in_front():
            h = user32.GetForegroundWindow()
            if not h:
                return False
            if h not in self._fg_cache:
                try:
                    exe, title = window_info(h)
                    want_exe, title_rx = self.target()
                    self._fg_cache[h] = is_raintree(exe, title, want_exe, title_rx)
                except Exception:
                    self._fg_cache[h] = False
            return self._fg_cache[h]

        def kproc(n_code, w_param, l_param):
            try:
                if n_code == 0 and self.keys and self.enabled():
                    k = ctypes.cast(l_param, ctypes.POINTER(KBDLLHOOKSTRUCT)).contents
                    if k.vkCode == VK_BACKTICK:
                        mods = any(user32.GetAsyncKeyState(v) & 0x8000 for v in (0x10, 0x11, 0x12, 0x5B, 0x5C))
                        what = key_decision(k.vkCode, w_param, bool(k.flags & LLKHF_INJECTED), mods,
                                            raintree_in_front())
                        if what == "cue":
                            if not self._key_held:   # holding the key down repeats it: one cue per press
                                pt = POINT()
                                user32.GetPhysicalCursorPos(ctypes.byref(pt))
                                x, y = cue_point(self._last_click, self.clock(), (pt.x, pt.y))
                                self._q.put_nowait(("key", x, y))
                            self._key_held = True
                            return 1          # the ` never reaches Raintree (no stray ` in a comment box)
                        if what == "swallow":
                            self._key_held = False
                            return 1
            except Exception:
                pass
            return user32.CallNextHookEx(None, n_code, w_param, l_param)

        self._kproc = HOOKPROC(kproc)
        self._khook = user32.SetWindowsHookExW(13, self._kproc, kernel32.GetModuleHandleW(None), 0)  # WH_KEYBOARD_LL
        if not self._khook:
            self.keys = False    # the middle-click still works
        if not self._hook:
            self.error = f"Windows would not start the mouse watcher (error {ctypes.GetLastError()})."
            ready.set()
            return
        ready.set()
        msg = wintypes.MSG()
        while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
            user32.TranslateMessage(ctypes.byref(msg))
            user32.DispatchMessageW(ctypes.byref(msg))
        user32.UnhookWindowsHookEx(self._hook)
        self._hook = None
        if getattr(self, "_khook", None):
            user32.UnhookWindowsHookEx(self._khook)
            self._khook = None

    def stop(self):
        if sys.platform != "win32":
            return
        try:
            import ctypes
            if self._tid:
                ctypes.windll.user32.PostThreadMessageW(self._tid, 0x0012, 0, 0)  # WM_QUIT
            self._q.put(None)
        except Exception:
            pass
        self._thread = None


def window_info(h):
    """(program file, title) of a top-level window."""
    import ctypes
    from ctypes import wintypes
    user32, kernel32 = ctypes.windll.user32, ctypes.windll.kernel32
    user32.GetAncestor.argtypes = [wintypes.HWND, wintypes.UINT]
    user32.GetAncestor.restype = wintypes.HWND
    root = user32.GetAncestor(h, 2) or h
    buf = ctypes.create_unicode_buffer(256)
    user32.GetWindowTextW(root, buf, 256)
    pid = wintypes.DWORD()
    user32.GetWindowThreadProcessId(root, ctypes.byref(pid))
    exe = ""
    kernel32.OpenProcess.restype = wintypes.HANDLE
    hp = kernel32.OpenProcess(0x1000, False, pid.value)
    if hp:
        n = wintypes.DWORD(520)
        path = ctypes.create_unicode_buffer(520)
        if kernel32.QueryFullProcessImageNameW(hp, 0, path, ctypes.byref(n)):
            exe = path.value
        kernel32.CloseHandle(hp)
    return exe, buf.value


def window_at_point(x, y):
    """(program file, title) of the top-level window under a screen point (physical pixels)."""
    import ctypes
    from ctypes import wintypes
    user32, kernel32 = ctypes.windll.user32, ctypes.windll.kernel32

    class POINT(ctypes.Structure):
        _fields_ = [("x", ctypes.c_long), ("y", ctypes.c_long)]

    user32.WindowFromPhysicalPoint.argtypes = [POINT]
    user32.WindowFromPhysicalPoint.restype = wintypes.HWND
    user32.GetAncestor.argtypes = [wintypes.HWND, wintypes.UINT]
    user32.GetAncestor.restype = wintypes.HWND
    user32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
    user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
    kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.QueryFullProcessImageNameW.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR,
                                                    ctypes.POINTER(wintypes.DWORD)]
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    h = user32.WindowFromPhysicalPoint(POINT(int(x), int(y)))
    if not h:
        return "", ""
    root = user32.GetAncestor(h, 2) or h  # GA_ROOT
    buf = ctypes.create_unicode_buffer(256)
    user32.GetWindowTextW(root, buf, 256)
    title = buf.value
    pid = wintypes.DWORD()
    user32.GetWindowThreadProcessId(root, ctypes.byref(pid))
    exe = ""
    hp = kernel32.OpenProcess(0x1000, False, pid.value)  # PROCESS_QUERY_LIMITED_INFORMATION
    if hp:
        n = wintypes.DWORD(520)
        path = ctypes.create_unicode_buffer(520)
        if kernel32.QueryFullProcessImageNameW(hp, 0, path, ctypes.byref(n)):
            exe = path.value
        kernel32.CloseHandle(hp)
    return exe, title

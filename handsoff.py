"""Hands-off guard: notices when a person uses the mouse or keyboard while Autopilot is driving Raintree.

Windows marks input that a program sends (as Autopilot does) as "injected", so Autopilot's own clicks and
keys are never mistaken for yours. Only real input counts. It never blocks or changes any input; it only
tells the Autopilot window, which then pauses the run until you press Resume.

No extra install and no administrator rights are needed (standard Windows hooks through ctypes).
"""
import os
import queue
import sys
import threading
import time

# Windows messages
WM_MOUSEMOVE, WM_LBUTTONDOWN, WM_RBUTTONDOWN, WM_MBUTTONDOWN = 0x0200, 0x0201, 0x0204, 0x0207
WM_MOUSEWHEEL, WM_XBUTTONDOWN = 0x020A, 0x020B
WM_KEYDOWN, WM_SYSKEYDOWN = 0x0100, 0x0104
VK_ESCAPE = 0x1B
LLMHF_INJECTED, LLKHF_INJECTED = 0x01, 0x10


def banner_state(running, paused):
    """What the always-on-top banner should say: (text, kind) or None when it should be hidden."""
    if paused:
        return ("PAUSED: you used the mouse or keyboard. Check Raintree, then press Resume in the Autopilot window.", "paused")
    if running:
        return ("AUTOPILOT RUNNING: please don't touch the mouse or keyboard.  (Esc stops)", "running")
    return None


def classify(message, mouse_flags=0, key_flags=0):
    """A Windows hook message -> ('move' | 'click' | 'wheel' | 'key', injected) or None to ignore."""
    if message == WM_MOUSEMOVE:
        return "move", bool(mouse_flags & LLMHF_INJECTED)
    if message in (WM_LBUTTONDOWN, WM_RBUTTONDOWN, WM_MBUTTONDOWN, WM_XBUTTONDOWN):
        return "click", bool(mouse_flags & LLMHF_INJECTED)
    if message == WM_MOUSEWHEEL:
        return "wheel", bool(mouse_flags & LLMHF_INJECTED)
    if message in (WM_KEYDOWN, WM_SYSKEYDOWN):
        return "key", bool(key_flags & LLKHF_INJECTED)
    return None


class InputGuard:
    """Calls on_touch(kind) when a person (not Autopilot) uses the mouse or keyboard while active() is true.

    move_pixels: how far the pointer must be swept within a second to count (0 = pointer movement is ignored;
    clicks, wheel and key presses always count). Esc never counts (it is the stop key), and nothing counts
    while the pointer or the keyboard focus is in the Autopilot window itself, so you can press its buttons."""

    def __init__(self, on_touch, active=lambda: True, move_pixels=80, own_pid=None, pid_at=None, foreground_pid=None,
                 debounce=1.0, clock=time.monotonic):
        self.on_touch, self.active, self.move_pixels = on_touch, active, move_pixels
        self.own_pid = own_pid or os.getpid()
        self.pid_at = pid_at or window_pid_at_point
        self.foreground_pid = foreground_pid or foreground_window_pid
        self.debounce, self.clock = debounce, clock
        self._anchor = None
        self._last_fire = -1e9
        self._q = queue.Queue()
        self._tid = None
        self._hooks = []
        self._thread = None
        self.error = ""

    def consume(self, kind, x=0, y=0, injected=False, vk=0):
        """True if this event counted as a touch (and on_touch was called)."""
        if injected or not self.active():
            self._anchor = None
            return False
        if kind == "key":
            if vk == 0xC0:   # update 69: ` is the queue key, not a touch
                return False
            if vk == VK_ESCAPE:
                return False
            try:
                if self.foreground_pid() == self.own_pid:  # typing in the Autopilot window itself
                    return False
            except Exception:
                pass
        else:
            try:
                if self.pid_at(x, y) == self.own_pid:  # pointing at the Autopilot window (its Pause / Stop / Resume buttons)
                    self._anchor = None
                    return False
            except Exception:
                pass
            if kind == "move":
                if not self.move_pixels:
                    return False
                now = self.clock()
                if self._anchor is None or now - self._anchor[2] > 1.0:
                    self._anchor = (x, y, now)
                    return False
                if ((x - self._anchor[0]) ** 2 + (y - self._anchor[1]) ** 2) ** 0.5 < self.move_pixels:
                    return False
                self._anchor = None
        now = self.clock()
        if now - self._last_fire < self.debounce:
            return False
        self._last_fire = now
        self.on_touch(kind)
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

    # -- Windows hooks (mouse and keyboard in one thread)
    def start(self):
        """Returns (ok, message)."""
        if sys.platform != "win32":
            return False, "The hands-off guard works on Windows only."
        if self._thread:
            return True, "already running"
        ready = threading.Event()
        threading.Thread(target=self._consume_loop, daemon=True).start()
        self._thread = threading.Thread(target=self._run_hooks, args=(ready,), daemon=True)
        self._thread.start()
        ready.wait(5)
        return (False, self.error) if self.error else (True, "listening")

    def _run_hooks(self, ready):
        import ctypes
        from ctypes import wintypes
        user32, kernel32 = ctypes.windll.user32, ctypes.windll.kernel32
        LRESULT = ctypes.c_ssize_t

        class POINT(ctypes.Structure):
            _fields_ = [("x", ctypes.c_long), ("y", ctypes.c_long)]

        class MSLLHOOKSTRUCT(ctypes.Structure):
            _fields_ = [("pt", POINT), ("mouseData", wintypes.DWORD), ("flags", wintypes.DWORD),
                        ("time", wintypes.DWORD), ("dwExtraInfo", ctypes.c_size_t)]

        class KBDLLHOOKSTRUCT(ctypes.Structure):
            _fields_ = [("vkCode", wintypes.DWORD), ("scanCode", wintypes.DWORD), ("flags", wintypes.DWORD),
                        ("time", wintypes.DWORD), ("dwExtraInfo", ctypes.c_size_t)]

        HOOKPROC = ctypes.WINFUNCTYPE(LRESULT, ctypes.c_int, ctypes.c_size_t, ctypes.c_ssize_t)
        user32.CallNextHookEx.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_size_t, ctypes.c_ssize_t]
        user32.CallNextHookEx.restype = LRESULT
        user32.SetWindowsHookExW.argtypes = [ctypes.c_int, HOOKPROC, wintypes.HINSTANCE, wintypes.DWORD]
        user32.SetWindowsHookExW.restype = ctypes.c_void_p
        kernel32.GetModuleHandleW.argtypes = [wintypes.LPCWSTR]
        kernel32.GetModuleHandleW.restype = wintypes.HMODULE
        last = {"x": -10000, "y": -10000}

        def mouse_proc(n_code, w_param, l_param):
            # Must return fast: note what happened and pass it on untouched.
            try:
                if n_code == 0 and self.active():
                    info = ctypes.cast(l_param, ctypes.POINTER(MSLLHOOKSTRUCT)).contents
                    c = classify(w_param, mouse_flags=info.flags)
                    if c and not c[1]:
                        if c[0] != "move" or abs(info.pt.x - last["x"]) + abs(info.pt.y - last["y"]) >= 4:
                            last["x"], last["y"] = info.pt.x, info.pt.y
                            self._q.put_nowait((c[0], info.pt.x, info.pt.y, False, 0))
            except Exception:
                pass
            return user32.CallNextHookEx(None, n_code, w_param, l_param)

        def key_proc(n_code, w_param, l_param):
            try:
                if n_code == 0 and self.active():
                    info = ctypes.cast(l_param, ctypes.POINTER(KBDLLHOOKSTRUCT)).contents
                    c = classify(w_param, key_flags=info.flags)
                    if c and not c[1]:
                        self._q.put_nowait(("key", 0, 0, False, info.vkCode))
            except Exception:
                pass
            return user32.CallNextHookEx(None, n_code, w_param, l_param)

        self._procs = (HOOKPROC(mouse_proc), HOOKPROC(key_proc))  # keep references so they aren't collected
        self._tid = kernel32.GetCurrentThreadId()
        hmod = kernel32.GetModuleHandleW(None)
        hm = user32.SetWindowsHookExW(14, self._procs[0], hmod, 0)   # WH_MOUSE_LL
        hk = user32.SetWindowsHookExW(13, self._procs[1], hmod, 0)   # WH_KEYBOARD_LL
        self._hooks = [h for h in (hm, hk) if h]
        if not self._hooks:
            self.error = f"Windows would not start the hands-off guard (error {ctypes.GetLastError()})."
            ready.set()
            return
        ready.set()
        msg = wintypes.MSG()
        while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
            user32.TranslateMessage(ctypes.byref(msg))
            user32.DispatchMessageW(ctypes.byref(msg))
        for h in self._hooks:
            user32.UnhookWindowsHookEx(h)
        self._hooks = []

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


def window_pid_at_point(x, y):
    """Process id of the window under a screen point (physical pixels), or None."""
    import ctypes
    from ctypes import wintypes
    user32 = ctypes.windll.user32

    class POINT(ctypes.Structure):
        _fields_ = [("x", ctypes.c_long), ("y", ctypes.c_long)]

    user32.WindowFromPhysicalPoint.argtypes = [POINT]
    user32.WindowFromPhysicalPoint.restype = wintypes.HWND
    user32.GetAncestor.argtypes = [wintypes.HWND, wintypes.UINT]
    user32.GetAncestor.restype = wintypes.HWND
    user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
    h = user32.WindowFromPhysicalPoint(POINT(int(x), int(y)))
    if not h:
        return None
    root = user32.GetAncestor(h, 2) or h
    pid = wintypes.DWORD()
    user32.GetWindowThreadProcessId(root, ctypes.byref(pid))
    return pid.value


def foreground_window_pid():
    import ctypes
    from ctypes import wintypes
    user32 = ctypes.windll.user32
    user32.GetForegroundWindow.restype = wintypes.HWND
    user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
    h = user32.GetForegroundWindow()
    pid = wintypes.DWORD()
    user32.GetWindowThreadProcessId(h, ctypes.byref(pid))
    return pid.value

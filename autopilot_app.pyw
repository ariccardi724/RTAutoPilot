"""
Raintree Autopilot - Floating Bar Desktop App (autopilot_app.pyw)

A long, flat, resizable bar that stays on top of your screen unless minimized.
- Type a checked-in patient ("First L", optional "(2)" for charges) and click the
  GREEN CHECK button to add them to the live queue (even while flying).
- Click the FLIGHT button to start completing queued notes off the Raintree
  Dashboard Sign-Off page (Draft Clinical Documents) continuously until stopped.
- Click the RED STOP button (or press Esc) to stop.
- Click Expand / Contract to show or hide the full queue, mode selector, and log.
"""

import json
import os
import queue
import re
import subprocess
import sys
import threading
import time
import urllib.request
from pathlib import Path

import tkinter as tk
from tkinter import ttk

try:
    import cue_hook  # middle-click cue: add the patient under the pointer to the queue
except Exception:  # the window still works without it
    cue_hook = None
try:
    import handsoff  # hands-off guard: pauses the run if you use the mouse or keyboard
except Exception:
    handsoff = None
try:
    import health  # what the RT / OCR / AI lights test, with a plain-English reason when one is orange
except Exception:
    health = None
try:
    import appicon  # the Autopilot icon on the window, taskbar, desktop and Start menu shortcuts
except Exception:
    appicon = None

HERE = Path(__file__).resolve().parent
RECIPE = HERE / "recipe.visit-start-by-name.json"
QUEUE_FILE = HERE / "queue.txt"
STOP_FILE = HERE / "stop.flag"
PAUSE_FILE = HERE / "pause.flag"
SHOTS_DIR = HERE / "failure_shots"
APP_VERSION = "70"
LOCAL_FILE = HERE / "settings.local.json"   # your own settings: updates never include this file
LOCAL_KEYS = ("window", "settings", "reword")
LOGBOOK_DIR = HERE / "logbook"              # the History tab: what happened, for reporting and debugging (update 54)
LOGBOOK_KEEP_DAYS = 7
REPORTS_DIR = HERE / "reports"              # "Report a problem" files, ready to attach in the chat
HANG_FILE = HERE / "hang_report.txt"
HISTORY_DIR = HERE / "history"              # today's results, so a restart doesn't lose them
AUDIT_DIR = HERE / "audit"


def deep_merge(base, over):
    out = dict(base or {})
    for k, v in (over or {}).items():
        out[k] = deep_merge(out[k], v) if isinstance(v, dict) and isinstance(out.get(k), dict) else v
    return out


def read_local():
    try:
        d = json.loads(LOCAL_FILE.read_text(encoding="utf-8"))
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def write_local(changes):
    """Merge changes into settings.local.json (creating it). Updates never overwrite this file."""
    cur = read_local() or {"_readme": "Your own Autopilot settings. Updates never replace this file. Anything here wins over the recipe."}
    new = deep_merge(cur, changes)
    tmp = LOCAL_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(new, indent=2), encoding="utf-8")
    os.replace(tmp, LOCAL_FILE)
    return new


def load_merged_recipe():
    """The recipe with your own settings laid over it (only window, settings and reword; never the steps)."""
    recipe = json.loads(RECIPE.read_text(encoding="utf-8"))
    return deep_merge(recipe, {k: v for k, v in read_local().items() if k in LOCAL_KEYS})


PLAIN = [
    (r"two patients match", "Two patients' names start the same way. Requeue to use more letters of the last name."),
    (r"not found in draft|no daily note draft", "No draft Daily Note was found for this patient on the sign-off list."),
    (r"only in signed off", "This patient's notes are already signed off, so there was nothing to do."),
    (r"prior notes", "Raintree wants an earlier note for this patient finished first."),
    (r"could not get into", "Autopilot couldn't type into a text box. Check that box by hand."),
    (r"charges show zero", "Charges came out as zero. Look at the Charges tab before signing."),
    (r"not confirmed|totals were not", "Autopilot couldn't confirm the charge totals. Look at the Charges tab before signing."),
    (r"8-minute", "The units don't match the minutes under the 8-minute rule. Look at the Charges tab."),
    (r"skipped item still shows", "An item you chose to skip still shows under Charges. Remove it by hand."),
    (r"nothing was skipped", "The item you chose to skip wasn't found in Activities, so nothing was skipped. Check Activities."),
    (r"same as another patient", "The reworded note is very close to another patient's today. Check that it isn't a copy."),
    (r"\bstuck\b|no progress", "Autopilot stopped making progress on this patient and moved on."),
    (r"mouse or keyboard", "You used the mouse or keyboard during this note. Check the note."),
    (r"save and return to note was not found", "The note was saved with Save and Exit instead of Save and Return. Check the note."),
    (r"could not see the note on screen to save", "The changes may not have been saved. Open the note and check."),
    (r"kept the original", "The rewording didn't pass the safety check, so your original text was kept."),
    (r"pop-up would not close", "A Raintree pop-up wouldn't close. Close it, then requeue."),
    (r"is not defined in the recipe", "A Skip choice isn't set up in the settings, so this patient wasn't run."),
    (r"stopped before reporting", "Autopilot stopped before finishing this patient. Check the note, then requeue if needed."),
]


def plain_reason(text):
    """A technical reason in plain words (the original is kept for 'Copy details')."""
    if not text:
        return ""
    hits = [msg for rx, msg in PLAIN if re.search(rx, text, re.I)]
    if hits:
        return " ".join(dict.fromkeys(hits))
    return re.sub(r"^check:\s*", "", text.strip())[:220]


def short_step(label):
    """'Reword Subjective Comments (with the note date)' -> 'Reword Subjective'."""
    t = re.sub(r"\(.*?\)", "", label or "").split(":")[0].strip()
    t = re.sub(r"\s+Comments\b", "", t)
    return (t[:30] + "\u2026") if len(t) > 31 else t


ATTENTION_STATES = ("check", "skipped", "notfound", "notrun")
REQUEUE_STATES = ("skipped", "notfound", "notrun")   # puts back in bulk; a Check patient is requeued from its own row


def suggest_entry(reason):
    """'Two patients match (...). Add more letters, for example Donna Rev.' -> 'Donna Rev' (None if the reason has no such fix)."""
    m = re.search(r"for example ([A-Za-z'\-]+(?: [A-Za-z'\-]+)+)", reason or "")
    if not m:
        return None
    good, _ = parse_queue(m.group(1))
    return f"{good[0][0]} {good[0][1]}" if good else None


FINISHED_STATES = ("done", "check", "skipped", "notfound", "found", "notrun")
RESULT_STATES = {"done": "Done", "check": "Check", "skipped": "Skipped", "notfound": "Not found", "found": "Found", "notrun": "Not run",
                 "cosigned": "Co-signed", "notsigned": "Not signed"}
RESULT_ORDER = ["Done", "Co-signed", "Check", "Not signed", "Skipped", "Not found", "Found", "Not run"]
COSIGN_LABEL = "\u270D Co-Sign"
ICON = HERE / "Raintree_Autopilot.ico" if (HERE / "Raintree_Autopilot.ico").exists() else HERE / "app.ico"

# Palette
NIGHT = "#0F1C2E"
DEEP = "#0B1624"
PANEL = "#16283F"
PANEL_HI = "#1F3A5C"
LINE = "#2A4466"
INK = "#E8F0F6"
MUTED = "#93A9BF"
SKY = "#38BDF8"
SKY_HI = "#7DD3FC"
GREEN = "#22C55E"
GREEN_HI = "#4ADE80"
RED = "#EF4444"
RED_HI = "#F87171"
TEAL = "#6CC9B8"
GOLD = "#F4C27C"
PEACH = "#F29A74"

STATUS = {
    "waiting":  ("Queued",    MUTED),
    "running":  ("Working",   SKY),
    "done":     ("Done",      TEAL),
    "skipped":  ("Skipped",   PEACH),
    "check":    ("Check",     GOLD),
    "notrun":   ("Stopped",   "#7D8FA3"),
    "found":    ("Found",     TEAL),
    "notfound": ("Not found", PEACH),
}

FONT = ("Segoe UI", 10)
FONT_SMALL = ("Segoe UI", 9)
FONT_BOLD = ("Segoe UI Semibold", 10)
FONT_ICON = ("Segoe UI Symbol", 11, "bold")

MODES = [
    ("run", "Run on its own"),
    ("step", "Ask me before each change"),
    ("dry", "Test only (Sign-Off check)"),
]

WORKFLOWS = ["1: note", "2: +charges"]


SKIP_TAG_RX = re.compile(r"\[\s*skip\s+([^\]]*)\]", re.I)
DEFAULT_SKIP_OPTIONS = [{"id": "MT", "label": "MT (Manual therapy code)"}]


def split_skip(entry):
    """'Donna R (2) [skip MT+Ice]' -> ('Donna R (2)', ['MT', 'ICE'])."""
    m = SKIP_TAG_RX.search(entry)
    if not m:
        return entry.strip(), []
    ids = [t.upper() for t in re.split(r"[+/&\s]+", m.group(1)) if t.strip()]
    return (entry[:m.start()] + " " + entry[m.end():]).strip(), ids


def skip_tag(ids):
    """['MT', 'ICE'] -> ' [skip MT+ICE]' (no commas, so it can sit inside the comma-separated queue)."""
    return f" [skip {'+'.join(ids)}]" if ids else ""


def parse_queue(raw):
    """'Donna R, Donna Rev (2) [skip MT]' or one per line -> ([('Donna','R',1,['MT']), ...], [bad])."""
    raw = "\n".join(ln for ln in (raw or "").splitlines() if not ln.strip().startswith("#"))  # a comment may hold commas
    entries = [e.strip() for e in re.split(r"[,;\n]+", raw) if e.strip()]
    good, bad = [], []
    for e in entries:
        e, skip = split_skip(e)
        wf = 1
        m = re.search(r"\(\s*([12])\s*\)\s*$", e)
        if m:
            wf, e = int(m.group(1)), e[:m.start()].strip()
        parts = e.replace(".", " ").split()
        if len(parts) >= 2 and re.fullmatch(r"[A-Za-z][A-Za-z'-]*", parts[-1]):
            cap = lambda w: re.sub(r"[A-Za-z]+", lambda m: m.group(0).capitalize(), w)
            good.append((" ".join(cap(p) for p in parts[:-1]), cap(parts[-1]), wf, skip))
        else:
            bad.append(e)
    return good, bad


class Patient:
    def __init__(self, first, initial, status="waiting", reason="", workflow=1, skip=None):
        self.first = first
        self.initial = initial
        self.status = status
        self.reason = reason
        self.workflow = workflow
        self.skip = list(skip or [])      # skip-option ids, e.g. ["MT"]
        self.skip_on = bool(self.skip)    # the Skip checkbox

    @property
    def label(self):
        return f"{self.first} {self.initial}"

    def queue_line(self):
        """How this patient is written in queue.txt and handed to the worker: 'Donna R (2) [skip MT]'."""
        return f"{self.label} ({self.workflow})" + (skip_tag(self.skip) if self.skip_on else "")


NEEDED_FILES = ("autopilot.py", "cosign.py", "recipe.visit-start-by-name.json", "health.py", "cue_hook.py", "handsoff.py")


def folder_problem(here):
    """'' if Autopilot is running from a proper folder; otherwise a plain explanation. The usual cause: the app was
    opened from inside the ZIP file, where Windows copies out only the one file you double-clicked."""
    here = Path(here)
    missing = [f for f in NEEDED_FILES if not (here / f).exists()]
    in_temp = False
    try:
        import tempfile
        in_temp = Path(tempfile.gettempdir()).resolve() in [here.resolve(), *here.resolve().parents]
    except Exception:
        pass
    in_zip = bool(re.search(r"\.zip", str(here), re.I))
    if not (missing or in_temp or in_zip):
        return ""
    why = []
    if in_zip or in_temp:
        why.append("Autopilot is running from a temporary folder, which usually means it was opened from inside the ZIP file.")
    if missing:
        why.append("These files are missing next to it: " + ", ".join(missing) + ".")
    return ("\n".join(why) + "\n\nThat is why the OCR and AI lights stay orange: Autopilot can't find its own files.\n\n"
            "To fix it: close Autopilot, right-click the ZIP file, choose Extract All..., and open the extracted "
            "folder. Run Start Floating Bar.bat from there (run setup.bat first if this is a new folder).\n\n"
            f"Running from: {here}")


def physical_rect(h):
    """A window's rectangle in real screen pixels. Autopilot's window is not DPI-aware, so at 125%/150% display
    scaling Windows hands it shrunken coordinates, while screen pictures are taken in real pixels."""
    if sys.platform != "win32" or not h:
        return None
    import ctypes
    from ctypes import wintypes
    u = ctypes.windll.user32
    r = wintypes.RECT()
    old = None
    try:
        f = u.SetThreadDpiAwarenessContext
        f.restype, f.argtypes = ctypes.c_void_p, [ctypes.c_void_p]
        old = f(ctypes.c_void_p(-4))          # per-monitor aware v2, for this one measurement
    except Exception:
        old = None
    try:
        if not u.GetWindowRect(wintypes.HWND(h), ctypes.byref(r)):
            return None
        return (r.left, r.top, r.right, r.bottom)
    finally:
        if old:
            try:
                u.SetThreadDpiAwarenessContext(ctypes.c_void_p(old))
            except Exception:
                pass


def mask_first_names(text, patients):
    """Hide patients' first names in a copy of the run log (the log shows 'Donna R'; the copy shows 'D**** R')."""
    for first in sorted({p.first for p in patients if p.first}, key=len, reverse=True):
        text = re.sub(rf"\b{re.escape(first)}\b", first[:1] + "*" * (len(first) - 1), text, flags=re.I)
    return text


def pathlib_name(path):
    return Path(str(path)).name


def readonly_key(state, keysym):
    """Key handling for a read-only but selectable text box: typing is blocked, selecting and copying are not.
    Returns None to let the key through, or "break" to swallow it."""
    if (state & 0x4) and keysym.lower() in ("c", "a", "insert"):
        return None
    return None if keysym in ("Left", "Right", "Up", "Down", "Home", "End", "Prior", "Next", "Shift_L", "Shift_R", "Control_L", "Control_R") else "break"


def python_for_worker():
    exe = Path(sys.executable)
    cand = exe.with_name("pythonw.exe") if exe.name.lower() == "python.exe" else exe
    if cand.exists():
        return str(cand)
    saved = HERE / "python_path.txt"
    if saved.exists():
        p = Path(saved.read_text(encoding="utf-8").strip())
        w = p.with_name("pythonw.exe")
        return str(w if w.exists() else p)
    return sys.executable


def window_titles():
    if sys.platform != "win32":
        return []
    import ctypes
    from ctypes import wintypes
    user32 = ctypes.windll.user32
    titles = []
    proc = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

    def cb(hwnd, _):
        if user32.IsWindowVisible(hwnd):
            n = user32.GetWindowTextLengthW(hwnd)
            if n:
                buf = ctypes.create_unicode_buffer(n + 1)
                user32.GetWindowTextW(hwnd, buf, n + 1)
                titles.append(buf.value)
        return True

    user32.EnumWindows(proc(cb), 0)
    return titles


class FloatingBarApp(tk.Tk):
    BAR_HEIGHT = 56
    EXPANDED_HEIGHT = 440

    def __init__(self):
        super().__init__()
        self.title("Raintree Autopilot")
        self.configure(bg=DEEP)
        self.geometry(f"860x{self.BAR_HEIGHT}+120+24")
        self.minsize(680, self.BAR_HEIGHT)
        try:
            if ICON.exists():
                self.iconbitmap(default=str(ICON))   # this window and every pop-up window it opens
        except Exception:
            pass

        self.patients = []
        self.selected = None
        self.flying = False          # True from Flight click until Red Stop click
        self.worker_active = False   # True while autopilot.py subprocess is running a patient
        self.current_patient = None
        self.proc = None
        self.msgs = queue.Queue()
        self.errors = []             # [(time, patient, error)] shown on the Errors tab
        self.last_msg_t = time.time()
        self.asking = False
        self.silent_flagged = False
        self.last_step = ""
        self.detail_buf = []           # the running patient's detailed record (shown only if the note fails)
        self.detail_who = None
        self._errors_waiting = False   # errors that came in during a patient: shown once nothing is running
        self._reexpand = False         # the panel was open when a patient started: open it again afterwards
        self._capture_on = None        # Autopilot hidden from screen pictures (while a patient runs)
        self._capture_hwnds = ()
        self._capture_warned = False

        self.mode = tk.StringVar(value="run")
        self.quick_wf = tk.IntVar(value=1)
        self.cosign_on = False       # Co-Sign chosen on the bar: the plane runs a batch sign-off instead of the queue
        self.cosign_running = False
        self.cosign_progress = ""
        self.cosign_summary = ""
        self.hide_while_working = tk.BooleanVar(value=False)
        self.expanded = False
        self.details_open = False
        self.finished_open = False   # the "Finished" group in the queue is collapsed until you open it
        self.flight_ids = set()      # the patients in the current run, for "3 of 7"
        self.step_trail = []         # the running patient's steps so far
        self._trail_lbl = None
        self._banner_lbl = None
        self._drag = None
        self._expanded_h = self.EXPANDED_HEIGHT

        self._styles()
        self._build()
        self._load_queue()

        # Always on top unless minimized
        self.attributes("-topmost", True)
        self.bind("<Unmap>", self._on_unmap)
        self.bind("<Map>", self._on_map)
        self.bind("<Delete>", self._delete_key)

        self.after(50, lambda: self._dark_title_bar(self))
        self.after(100, self._pump)
        threading.Thread(target=self._status_loop, daemon=True).start()
        self.cue = None
        self.cue_busy = False
        self.cue_pending = []
        self.cue_proc = None         # the helper that reads names; it stays running so the picture is taken at the click
        self._cue_lock = threading.Lock()
        self._cue_seq = 0
        self._cue_inflight = {}
        self.cue_probe = None        # set while "Test middle-click" is waiting for a click
        self._cue_ignored = set()    # windows already reported as "not Raintree", so the log isn't repeated
        self.paused = False
        self.guard = None
        self.banner = None
        self._banner_kind = None
        self.results = []
        self.after(600, self._start_cue)
        self.after(200, self._migrate_local)
        self.after(350, self._restore_ui)
        self.after(500, self._load_history)
        self.after(400, self._check_folder)
        self.after(900, self._start_guard)
        self.after(1800, self._screen_check)
        self.protocol("WM_DELETE_WINDOW", self._on_close)
        self.after(250, self._hide_titlebar)
        self.after(320, self._make_layered)
        self.after(600, lambda: self._log_event("app", "Started", f"Autopilot started (update {APP_VERSION})"))
        self.after(900, self._check_files_match)
        self.after(600, self._set_app_icon)
        self.after(2500, self._check_shortcuts)

    # ---------- the Autopilot icon: taskbar pinning, desktop and Start menu shortcuts
    def _set_app_icon(self):
        if appicon is None:
            return
        try:
            self._write_log("Icon: " + appicon.apply_to_window(self, HERE, python_for_worker()))
        except Exception as e:
            self._write_log(f"Icon: not set ({e})")

    def _check_shortcuts(self):
        if appicon is None or folder_problem(HERE):
            return   # never make shortcuts that point inside a ZIP or a temporary folder
        def work():
            try:
                msg = appicon.ensure_shortcuts(HERE, python_for_worker())
            except Exception as e:
                msg = f"Shortcuts: not checked ({e})"
            self.msgs.put(("log", msg))
        threading.Thread(target=work, daemon=True).start()

    def _on_unmap(self, event):
        if event.widget is self and self.state() == "iconic":
            self.attributes("-topmost", False)

    def _on_map(self, event):
        if event.widget is self and self.state() == "normal":
            self.attributes("-topmost", True)

    def _styles(self):
        st = ttk.Style(self)
        st.theme_use("clam")
        st.configure(".", font=FONT, background=NIGHT, foreground=INK, bordercolor=LINE,
                     lightcolor=PANEL, darkcolor=PANEL, troughcolor=NIGHT, focuscolor=SKY,
                     selectbackground=PANEL_HI, selectforeground=INK, insertcolor=INK)
        st.configure("TFrame", background=NIGHT)
        st.configure("TLabel", background=NIGHT, foreground=INK)
        st.configure("Muted.TLabel", background=NIGHT, foreground=MUTED, font=FONT_SMALL)
        st.configure("TCheckbutton", background=NIGHT, foreground=INK, font=FONT_SMALL,
                     indicatorbackground=PANEL, indicatorforeground=GOLD, indicatorcolor=PANEL)
        st.map("TCheckbutton", background=[("active", NIGHT)],
               indicatorcolor=[("selected", GOLD), ("pressed", PANEL_HI)])
        st.configure("TButton", font=FONT_SMALL, padding=(8, 3), background=PANEL, foreground=INK,
                     bordercolor=LINE)
        st.map("TButton", background=[("active", PANEL_HI), ("disabled", NIGHT)],
               foreground=[("disabled", "#5E728A")])
        st.configure("TCombobox", fieldbackground=PANEL, background=PANEL, foreground=INK,
                     arrowcolor=GOLD, bordercolor=LINE, padding=3)
        st.map("TCombobox", fieldbackground=[("readonly", PANEL), ("disabled", NIGHT)],
               foreground=[("readonly", INK), ("disabled", "#5E728A")])
        self.option_add("*TCombobox*Listbox.background", PANEL)
        self.option_add("*TCombobox*Listbox.foreground", INK)
        self.option_add("*TCombobox*Listbox.selectBackground", PANEL_HI)
        self.option_add("*TCombobox*Listbox.selectForeground", GOLD)
        st.configure("Vertical.TScrollbar", background=PANEL, troughcolor=NIGHT, bordercolor=NIGHT,
                     arrowcolor=MUTED)
        st.configure("TNotebook", background=NIGHT, bordercolor=LINE, tabmargins=(0, 2, 0, 0))
        st.configure("TNotebook.Tab", background=DEEP, foreground=MUTED, padding=(14, 5), font=FONT_SMALL)
        st.map("TNotebook.Tab", background=[("selected", NIGHT)], foreground=[("selected", GOLD)])
        st.configure("Treeview", background=PANEL, fieldbackground=PANEL, foreground=INK, rowheight=36,
                     bordercolor=LINE, font=FONT_SMALL)
        st.configure("Treeview.Heading", background=DEEP, foreground=MUTED, font=FONT_SMALL, relief="flat")
        st.map("Treeview", background=[("selected", PANEL_HI)], foreground=[("selected", INK)])

    def _dark_title_bar(self, win):
        if sys.platform != "win32":
            return
        try:
            import ctypes
            win.update_idletasks()
            hwnd = ctypes.windll.user32.GetParent(win.winfo_id())
            on = ctypes.c_int(1)
            for attr in (20, 19):
                if ctypes.windll.dwmapi.DwmSetWindowAttribute(hwnd, attr, ctypes.byref(on), 4) == 0:
                    break
        except Exception:
            pass

    def _build(self):
        # ---- TOP LONG FLAT FLOATING BAR (always visible)
        self.bar = tk.Frame(self, bg=DEEP, height=self.BAR_HEIGHT)
        self.bar.pack(side="top", fill="x")
        self.bar.pack_propagate(False)

        # Drag grip: with no title bar, this (and any empty part of the bar) moves the window
        self.grip = tk.Label(self.bar, text="\u22EE\u22EE", font=("Segoe UI", 11, "bold"), bg=DEEP, fg="#4F6680", cursor="fleur")
        self.grip.pack(side="left", padx=(6, 0))

        # Compact status dots (Raintree / OCR / Reword)
        dots = tk.Frame(self.bar, bg=DEEP)
        dots.pack(side="left", padx=(6, 8))
        self.lights = {}
        for key, short in (("raintree", "RT"), ("reader", "OCR"), ("reword", "AI")):
            f = tk.Frame(dots, bg=DEEP)   # kept for the light details, but not shown: the pill below says it all
            dot = tk.Label(f, text="\u25CF", font=("Segoe UI", 9), bg=DEEP, fg="#4F6680")
            dot.pack(side="left")
            lab = tk.Label(f, text=short, font=("Segoe UI", 8), bg=DEEP, fg=MUTED)
            lab.pack(side="left", padx=(2, 0))
            self.lights[key] = (dot, lab, short)
            for w in (f, dot, lab):
                w.bind("<Button-1>", lambda e, k=key: self._show_light(k))
                w.configure(cursor="hand2")
        self.light_state = {}
        self.light_why = {}
        self.pill = tk.Label(dots, text="\u25CF Checking\u2026", font=("Segoe UI", 9, "bold"), bg=DEEP, fg=MUTED, cursor="hand2", padx=4)
        self.pill.pack(side="left")
        self.pill.bind("<Button-1>", lambda e: self._show_status())

        # Patient entry (First + Last Initial)
        entry_wrap = tk.Frame(self.bar, bg=LINE, padx=1, pady=1)
        entry_wrap.pack(side="left", fill="x", expand=True, padx=(4, 6), pady=10)
        self.entry = tk.Entry(entry_wrap, bg=PANEL, fg=INK, insertbackground=INK,
                              relief="flat", font=FONT, bd=4)
        self.entry.pack(fill="both", expand=True)
        self._placeholder = "First L (e.g. Donna R)"
        self._set_placeholder()
        self.entry.bind("<FocusIn>", self._clear_placeholder)
        self.entry.bind("<FocusOut>", self._restore_placeholder)
        self.entry.bind("<Return>", lambda e: self._add())

        # Quick workflow toggle (1: Note / 2: +Chg)
        self.wf_btn = tk.Button(self.bar, text="1: Note", font=FONT_SMALL, bg=PANEL, fg=MUTED,
                                activebackground=PANEL_HI, activeforeground=GOLD,
                                relief="flat", bd=0, padx=8, pady=5, cursor="hand2",
                                command=self._toggle_quick_wf)
        self.wf_btn.pack(side="left", padx=(0, 6))

        # BUTTON 1: GREEN CHECK -> Add to queue
        self.add_btn = tk.Button(self.bar, text="\u2713", font=("Segoe UI", 13, "bold"),
                                 bg=GREEN, fg=DEEP, activebackground=GREEN_HI, activeforeground=DEEP,
                                 relief="flat", bd=0, width=3, cursor="hand2", command=self._add)
        self.add_btn.pack(side="left", padx=(0, 5), pady=9, fill="y")

        # BUTTON 2: FLIGHT -> Run queue continuously until stopped
        self.fly_btn = tk.Button(self.bar, text="\u2708", font=("Segoe UI Symbol", 13, "bold"),
                                 bg=SKY, fg=DEEP, activebackground=SKY_HI, activeforeground=DEEP,
                                 relief="flat", bd=0, width=3, cursor="hand2", command=self._start_flight)
        self.fly_btn.pack(side="left", padx=(0, 5), pady=9, fill="y")

        # BUTTON 3: RED STOP -> Stop queue
        self.stop_btn = tk.Button(self.bar, text="\u25A0", font=("Segoe UI", 11, "bold"),
                                  bg=PANEL, fg=RED, activebackground=RED, activeforeground=INK,
                                  relief="flat", bd=0, width=3, cursor="hand2",
                                  state="disabled", command=self._stop_flight)
        self.stop_btn.pack(side="left", padx=(0, 8), pady=9, fill="y")

        # Queue badge + Status text
        self.badge_lbl = tk.Label(self.bar, text="0 queued", font=FONT_SMALL, bg=DEEP, fg=GOLD, anchor="e")
        self.badge_lbl.pack(side="left", padx=(0, 6))
        self.hazard_lbl = tk.Label(self.bar, text="", font=("Segoe UI", 11, "bold"), bg=DEEP, fg=GOLD, cursor="hand2")
        self.hazard_lbl.pack(side="left", padx=(0, 6))
        self.hazard_lbl.bind("<Button-1>", lambda e: self._show_attention())
        self.progress_fill = tk.Frame(self.bar, bg=SKY, height=3)   # thin line along the bottom of the bar during a run

        # Close and minimize (the window has no title bar, so they live here)
        self.close_btn = tk.Button(self.bar, text="\u2715", font=("Segoe UI", 10, "bold"), bg=DEEP, fg=MUTED,
                                   activebackground=RED, activeforeground=INK, relief="flat", bd=0, width=3,
                                   cursor="hand2", command=self._on_close)
        self.close_btn.pack(side="right", padx=(0, 4), pady=9, fill="y")
        self.min_btn = tk.Button(self.bar, text="\u2013", font=("Segoe UI", 11, "bold"), bg=DEEP, fg=MUTED,
                                 activebackground=PANEL_HI, activeforeground=GOLD, relief="flat", bd=0, width=3,
                                 cursor="hand2", command=self.iconify)
        self.min_btn.pack(side="right", padx=(0, 2), pady=9, fill="y")

        # Collapse / Expand the whole panel: Collapse leaves just this bar
        self.expand_btn = tk.Button(self.bar, text="\u25BE Expand", font=("Segoe UI", 9, "bold"),
                                    bg=PANEL, fg=INK, activebackground=PANEL_HI, activeforeground=GOLD,
                                    relief="flat", bd=0, padx=8, cursor="hand2",
                                    command=self._toggle_expand)
        self.expand_btn.pack(side="right", padx=(0, 8), pady=9, fill="y")
        for w in (self.bar, self.grip, dots, self.badge_lbl):   # drag the window by the bar
            w.bind("<ButtonPress-1>", self._drag_start)
            w.bind("<B1-Motion>", self._drag_move)
            w.bind("<ButtonRelease-1>", self._drag_end)
        self.grip.bind("<Double-Button-1>", lambda e: self._snap_top())

        # Thin gold divider
        tk.Frame(self, bg=GOLD, height=2).pack(side="top", fill="x")

        # ---- EXPANDABLE DRAWER (hidden when contracted to flat bar)
        self.drawer = tk.Frame(self, bg=NIGHT)

        # Status + mode bar inside drawer
        top_ctrl = tk.Frame(self.drawer, bg=NIGHT)
        top_ctrl.pack(fill="x", padx=12, pady=(8, 4))
        self.now_lbl = tk.Label(top_ctrl, text="Idle — Sign-Off page ready.", font=FONT_SMALL,
                                bg=NIGHT, fg=SKY, anchor="w")
        self.now_lbl.pack(side="left", fill="x", expand=True)

        ttk.Button(top_ctrl, text="\u25B4 Collapse to bar", command=self._toggle_expand).pack(side="right", padx=(6, 0))
        tk.Label(top_ctrl, text=f"update {APP_VERSION}", font=FONT_SMALL, bg=NIGHT, fg=MUTED).pack(side="right", padx=(6, 0))
        self.strength_box = ttk.Combobox(top_ctrl, state="readonly", values=["Rewording: Standard", "Rewording: Light"], width=19, font=FONT_SMALL)
        self.strength_box.current(1 if str(load_merged_recipe().get("reword", {}).get("strength", "standard")).lower() == "light" else 0)
        self.strength_box.bind("<<ComboboxSelected>>", lambda e: self._set_strength(self.strength_box.current()))
        self.strength_box.pack(side="right", padx=(6, 0))
        # update 62: which display scaling you use (Auto measures Raintree's monitor); only used to check the screen
        self.SCALES = ["auto", "100", "125", "150"]
        self.scale_box = ttk.Combobox(top_ctrl, state="readonly", width=14, font=FONT_SMALL,
                                      values=["Scaling: Auto", "Scaling: 100%", "Scaling: 125%", "Scaling: 150%"])
        cur = str(load_merged_recipe().get("settings", {}).get("display_scaling", "auto")).strip().rstrip("%").lower()
        self.scale_box.current(self.SCALES.index(cur) if cur in self.SCALES else 0)
        self.scale_box.bind("<<ComboboxSelected>>", lambda e: self._set_scaling(self.scale_box.current()))
        self.scale_box.pack(side="right", padx=(6, 0))
        self.mode_box = ttk.Combobox(top_ctrl, state="readonly", values=[t for _, t in MODES],
                                     font=FONT_SMALL, width=24)
        self.mode_box.current(0)
        self.mode_box.bind("<<ComboboxSelected>>",
                           lambda e: self.mode.set(MODES[self.mode_box.current()][0]))
        self.mode_box.pack(side="right")
        self.resume_btn = tk.Button(top_ctrl, text="Resume", font=FONT_BOLD, bg=GOLD, fg=DEEP, relief="flat", bd=0,
                                    padx=10, pady=1, command=self._resume_run)  # shown only while paused

        self.tabs = ttk.Notebook(self.drawer)
        self.tabs.pack(fill="both", expand=True, padx=8, pady=(0, 6))
        self.queue_tab = tk.Frame(self.tabs, bg=NIGHT)
        self.results_tab = tk.Frame(self.tabs, bg=NIGHT)
        self.errors_tab = tk.Frame(self.tabs, bg=NIGHT)
        self.history_tab = tk.Frame(self.tabs, bg=NIGHT)
        self.tabs.add(self.queue_tab, text="Queue")
        self.tabs.add(self.results_tab, text="Results")
        self.tabs.add(self.errors_tab, text="Errors")
        self.tabs.add(self.history_tab, text="History")
        self._build_results_tab()
        self._build_errors_tab()
        try:
            self._build_history_tab()
        except Exception as e:   # update 57: the History tab must never stop Autopilot from opening
            _record_callback_error(type(e), e, e.__traceback__)
            self.hist_tree = None

        self.hint_lbl = tk.Label(self.queue_tab,
                                 text="Green \u2713 adds checked-in patient | Flight \u2708 runs continuously off Dashboard Sign-Off | Red \u25A0 stops.",
                                 font=FONT_SMALL, bg=NIGHT, fg=MUTED, anchor="w")
        self.hint_lbl.pack(fill="x", padx=12, pady=(0, 6))

        # Scrollable queue list
        box = tk.Frame(self.queue_tab, bg=LINE, padx=1, pady=1)
        box.pack(fill="both", expand=True, padx=12, pady=(0, 6))
        inner = tk.Frame(box, bg=PANEL)
        inner.pack(fill="both", expand=True)
        self.canvas = tk.Canvas(inner, bg=PANEL, highlightthickness=0, borderwidth=0)
        bar = ttk.Scrollbar(inner, orient="vertical", command=self.canvas.yview)
        self.rows = tk.Frame(self.canvas, bg=PANEL)
        self.rows.bind("<Configure>", lambda e: self.canvas.configure(scrollregion=self.canvas.bbox("all")))
        self._rows_win = self.canvas.create_window((0, 0), window=self.rows, anchor="nw")
        self.canvas.bind("<Configure>", lambda e: self.canvas.itemconfigure(self._rows_win, width=e.width))
        self.canvas.configure(yscrollcommand=bar.set)
        self.canvas.pack(side="left", fill="both", expand=True)
        bar.pack(side="right", fill="y")
        self.canvas.bind_all("<MouseWheel>", lambda e: self.canvas.yview_scroll(int(-e.delta / 120), "units"))

        # Drawer footer tools
        foot = tk.Frame(self.queue_tab, bg=NIGHT)
        foot.pack(fill="x", padx=12, pady=(0, 8))
        ttk.Checkbutton(foot, text="Auto-hide bar while working", variable=self.hide_while_working).pack(side="left")
        ttk.Button(foot, text="Clear finished", command=self._clear_finished).pack(side="right", padx=(6, 0))
        self.details_btn = ttk.Button(foot, text="Show log", command=self._toggle_details)
        self.details_btn.pack(side="right")
        ttk.Button(foot, text="Copy log", command=self._copy_log).pack(side="right", padx=(0, 6))
        foot2 = tk.Frame(self.queue_tab, bg=NIGHT)
        foot2.pack(fill="x", padx=12, pady=(0, 8))
        self.drafts_btn = ttk.Button(foot2, text="Queue all drafts", command=self._queue_all_drafts)
        self.drafts_btn.pack(side="left")
        self.setup_btn = ttk.Button(foot2, text="Check setup", command=self._check_setup)
        self.setup_btn.pack(side="left", padx=(6, 0))
        self.cue_test_btn = ttk.Button(foot2, text="Test middle-click", command=self._cue_test)
        self.cue_test_btn.pack(side="left", padx=(6, 0))
        self.requeue_btn = ttk.Button(foot2, text="Requeue skipped", command=self._requeue_skipped, state="disabled")
        self.requeue_btn.pack(side="left", padx=(6, 0))

        self.log_header = tk.Label(self.queue_tab, text="\u25B8 Log (click to open)", font=FONT_SMALL, bg=NIGHT, fg=MUTED,
                                   anchor="w", cursor="hand2")
        self.log_header.pack(fill="x", padx=12, pady=(0, 4))
        self.log_header.bind("<Button-1>", lambda e: self._toggle_details())
        self.log = tk.Text(self.queue_tab, height=7, font=("Consolas", 8), bg=DEEP, fg=INK, relief="flat",
                           highlightthickness=1, highlightbackground=LINE, wrap="word", state="disabled")

    # ---------- middle-click on a patient: add them to the queue
    def _recipe_settings(self):
        try:
            data = load_merged_recipe()
        except Exception:
            data = {}
        return data.get("settings", {}), data.get("window", {})

    def _start_cue(self):
        if cue_hook is None:
            return
        settings, _ = self._recipe_settings()
        cfg = settings.get("cue", {})
        if cfg.get("enabled", True) is False:
            return

        def target():  # asked at every press, so a program Autopilot learns later is picked up
            _, win = self._recipe_settings()
            return win.get("process", ""), win.get("title_re", "raintree")

        self.cue = cue_hook.MouseCue(self._on_cue, target=target, on_event=self._on_cue_event)
        self.cue.keys = cfg.get("backtick", True) is not False   # update 69: click a name, then press `
        ok, msg = self.cue.start()
        if ok:
            self._write_log("Mouse cue ready: middle-click a patient in Raintree, or click their name (or note) "
                            "and press the ` key (under Esc), to add them to the queue. "
                            "Press 'Test middle-click' if it does not work.")
            self.after(1200, self._cue_warm_up)
        else:
            self._write_log(f"Mouse cue is off: {msg}")
            self.hint_lbl.configure(text="Middle-click queuing is off: " + str(msg)[:110], fg=PEACH)
            self.cue = None

    # -- the name reader: a helper that stays running, so the picture is taken at the click, not after a program starts up
    def _cue_warm_up(self):
        with self._cue_lock:
            self._cue_server_locked()

    def _cue_server_locked(self):
        proc = self.cue_proc
        if proc is not None and proc.poll() is None:
            return proc
        cmd = [python_for_worker(), str(HERE / "autopilot.py"), "cue-server", "--recipe", str(RECIPE),
               "--ignore-pid", str(os.getpid())]
        try:
            proc = subprocess.Popen(cmd, cwd=str(HERE), stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                    text=True, encoding="utf-8", bufsize=1,
                                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        except Exception:
            self.cue_proc = None
            return None
        self.cue_proc = proc
        threading.Thread(target=self._cue_reader, args=(proc,), daemon=True).start()
        return proc

    def _cue_reader(self, proc):
        try:
            for line in proc.stdout:
                line = line.strip()
                if not line.startswith("{"):
                    continue
                try:
                    data = json.loads(line)
                except ValueError:
                    continue
                if not data.get("ready"):
                    self.msgs.put(("cue_result", data))
        except Exception:
            pass
        self.msgs.put(("cue_server_down", proc))

    def _cue_send(self, x, y, probe=False):
        """Hand a click to the helper at once (this runs on the mouse watcher's thread, right when you click)."""
        debug = None
        if probe:
            try:
                SHOTS_DIR.mkdir(exist_ok=True)
            except OSError:
                pass
            debug = str(SHOTS_DIR / f"fail_cue_test_{time.strftime('%H%M%S')}.png")  # 'fail_' so it is deleted after a few days
        with self._cue_lock:
            proc = self._cue_server_locked()
            if proc is not None:
                self._cue_seq += 1
                rid = self._cue_seq
                self._cue_inflight[rid] = {"probe": probe, "x": x, "y": y}
                try:
                    proc.stdin.write(json.dumps({"id": rid, "x": x, "y": y, "debug": debug}) + "\n")
                    proc.stdin.flush()
                    return True
                except Exception:
                    self._cue_inflight.pop(rid, None)
                    self.cue_proc = None
        threading.Thread(target=self._cue_read_oneshot, args=(x, y, probe), daemon=True).start()  # helper unavailable: the slower way
        return False

    def _on_cue(self, x, y):
        if not self.cue_probe:   # a test is running: it reports instead of queuing
            self._cue_send(x, y)

    def _on_cue_event(self, e):
        """Called on the watcher's thread for every middle-click: during a test, the picture is taken right now."""
        probe = self.cue_probe
        if probe and not probe["got"]:
            probe["got"] = e
            self._cue_send(e["x"], e["y"], probe=True)
        self.msgs.put(("cue_event", e))

    def _cue_answer(self, data):
        with self._cue_lock:
            info = self._cue_inflight.pop(data.get("id"), None)
        if (info or {}).get("probe") or data.get("_probe"):
            e = (self.cue_probe or {}).get("got")
            if e:
                self._probe_result((e, data))
            return
        self._cue_done(data)

    def _cue_say(self, text, color=None, beep=False):
        self.hint_lbl.configure(text=text, fg=color or TEAL)
        if not self.worker_active and not self.flying:
            before = self.now_lbl.cget("text")
            self.now_lbl.configure(text=text)
            self.after(4000, lambda: self.now_lbl.cget("text") == text and self.now_lbl.configure(text=before))
        if beep and self._recipe_settings()[0].get("cue", {}).get("beep", True):
            self.bell()

    def _cue_request(self, xy):
        self._cue_send(xy[0], xy[1])

    def _cue_event(self, e):
        """What happened to a middle-click, written to the log (once per window for ignored clicks)."""
        reason = e.get("reason")
        if self.cue_probe:   # a test is running: its own report says everything
            return
        if reason == "matched":
            self._write_log(("` in Raintree" if e.get("kind") == "key" else "Middle-click in Raintree") +
                            ": reading the name on that row...")
        elif reason == "not_raintree":
            key = (e.get("exe"), e.get("title"))
            seen = self._cue_ignored
            if key not in seen:  # say it once per window, not on every click
                seen.add(key)
                want = f" or the program {e['want_exe']}" if e.get("want_exe") else ""
                self._write_log(f"Middle-click ignored: the window under the pointer is {e.get('exe') or '(unknown program)'}"
                                f" (title: \"{e.get('title', '')}\"), which is not recognized as Raintree "
                                f"(Autopilot looks for a window title like {e.get('title_rx')}{want}). "
                                "If this IS Raintree, press 'Test middle-click' and follow the message.")
        elif reason == "lookup_failed":
            self._write_log(f"Middle-click: could not look at the window under the pointer ({e.get('detail')}).")

    def _cue_test(self):
        if self.worker_active or getattr(self, "cue_probe", None):
            return
        self.cue_probe = {"got": None, "until": time.time() + 25}
        self.hint_lbl.configure(text="Test: switch to Raintree and middle-click on a patient's name within 25 seconds.", fg=SKY)
        self.now_lbl.configure(text="Test: middle-click a patient's name in Raintree now (25 seconds)...")
        self.after(25000, self._probe_timeout)

    def _cue_read_oneshot(self, x, y, probe=False):
        """The slower way (a new program per click), used only if the helper can't run."""
        cmd = [python_for_worker(), str(HERE / "autopilot.py"), "read-name", "--recipe", str(RECIPE), "--x", str(x), "--y", str(y)]
        try:
            r = subprocess.run(cmd, cwd=str(HERE), capture_output=True, text=True, encoding="utf-8", timeout=60,
                               creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            lines = [ln for ln in (r.stdout or "").splitlines() if ln.strip().startswith("{")]
            data = json.loads(lines[-1]) if lines else {"ok": False, "reason": "error", "detail": (r.stderr or "no answer")[-200:]}
        except Exception as ex:
            data = {"ok": False, "reason": "error", "detail": str(ex)[:150]}
        data["_probe"] = probe
        self.msgs.put(("cue_result", data))

    @staticmethod
    def _mask_name(name):
        return " ".join(w[:1] + "*" * (len(w) - 1) for w in name.split())

    def _probe_report(self, e, data):
        """(text, extra buttons) explaining each stage of one middle-click. Patient names are masked."""
        lines = ["Test of the middle-click", "",
                 f"1. The mouse watcher saw your middle-click at ({e['x']}, {e['y']}): YES", "",
                 f"2. The window under the pointer: program {e.get('exe') or '(unknown)'}, title \"{e.get('title', '')}\"",
                 f"   Recognized as Raintree: {'YES' if e.get('matched') else 'NO'} "
                 f"(looks for a title like {e.get('title_rx')}" + (f" or the program {e['want_exe']}" if e.get("want_exe") else "") + ")", ""]
        extra = []
        if data.get("ok"):
            lines.append(f"3. Reading the name on that row: found a name, written '{data.get('style', '?')}' "
                         f"(shown masked as {self._mask_name(data.get('entry', ''))}). The reader saw {data.get('words')} words in {data.get('rows')} rows.")
        elif data.get("reason") == "no_name":
            lines.append(f"3. Reading the name on that row: NO NAME FOUND. The reader saw {data.get('words')} words in {data.get('rows')} rows near the pointer.")
        else:
            lines.append(f"3. Reading the name on that row: FAILED ({data.get('detail') or data.get('reason')}).")
        if data.get("capture"):
            lines.append(f"   A picture of what Autopilot saw is saved as {pathlib_name(data['capture'])} in the failure_shots folder "
                         "(red cross = where you clicked, green box = the row it read). It shows patient names, so it is deleted after a few days.")
        lines.append("")
        if not e.get("matched"):
            lines.append("RESULT: Autopilot ignored the click because it doesn't think this window is Raintree.")
            if e.get("exe"):
                lines.append(f"If {e['exe']} IS Raintree, press 'Use {e['exe']} as Raintree' below (only if it really is), then test again.")
                extra.append((f"Use {e['exe']} as Raintree", lambda status, exe=e["exe"]: status.configure(text=self._set_raintree_program(exe))))
        elif data.get("ok"):
            lines.append("RESULT: everything works. A normal middle-click on a patient's line will add them to the queue. "
                         "Check the picture: the green box should be on the row you clicked.")
        elif data.get("reason") == "no_name":
            lines.append("RESULT: the click was accepted, but no patient name could be read from that row. Middle-click directly on a "
                         "patient's line in the schedule or sign-off list (not on a heading or blank space). If you did, run 'Check setup' "
                         "on that screen: it shows how names are written.")
        else:
            lines.append("RESULT: the click was accepted, but reading the screen failed. Run 'Check setup' and 'Run full diagnostic'.")
        return "\n".join(lines), extra

    def _probe_result(self, payload):
        e, data = payload
        self.cue_probe = None
        text, extra = self._probe_report(e, data)
        if data.get("capture"):
            extra = list(extra) + [("Open the picture", lambda status, path=data["capture"]: status.configure(text=self._open_path(path)))]
        self.now_lbl.configure(text="Test finished.")
        self._text_dialog("Test middle-click", text, extra=extra, save_name="middle_click_test")

    def _probe_timeout(self):
        probe = getattr(self, "cue_probe", None)
        if not probe or probe["got"]:
            return
        self.cue_probe = None
        self.now_lbl.configure(text="Test finished: no middle-click was seen.")
        running = "The mouse watcher is running." if self.cue else "The mouse watcher is NOT running (see the log for 'Mouse cue is off')."
        self._text_dialog("Test middle-click", "Test of the middle-click\n\nNo middle-click reached Autopilot within 25 seconds.\n\n" + running +
                          "\n\nThings that can cause this:\n- You middle-clicked on a window other than Raintree and it was debounced, or clicked outside the 25 seconds.\n"
                          "- Security software, or Raintree running as administrator, can stop a normal program seeing mouse clicks.\n"
                          "- Some mice send something other than a middle-click for the wheel; check the mouse software.\n"
                          "- Try the click again with the Autopilot window open (not minimized), right after pressing the test button.",
                          save_name="middle_click_test")

    @staticmethod
    def _open_path(path):
        try:
            os.startfile(str(path))
            return "Opened."
        except Exception:
            return f"Saved at {path}"

    def _set_raintree_program(self, exe):
        """Remember which program is Raintree, in settings.local.json (updates never overwrite it)."""
        try:
            write_local({"window": {"process": exe}})
        except Exception as ex:
            return f"Could not save the setting ({ex})."
        return f"Saved: {exe} is now treated as Raintree (in settings.local.json). Press 'Test middle-click' again."

    def _cue_done(self, data):
        if data.get("ok"):
            status, label = self._queue_patient(data["entry"])
            read = f" (read: {data['full']})" if data.get("full") else ""
            if status == "added":
                self._cue_say(f"Added {label} to the queue{read}.", TEAL, beep=True)
            elif status == "duplicate":
                self._cue_say(f"{label} is already in the queue{read}.", GOLD)
            else:
                self._cue_say(f"Couldn't use \"{data['entry']}\" as a name.", PEACH)
        elif data.get("reason") == "no_name":
            self._cue_say("No patient name there. Middle-click right on a name in the schedule.", PEACH)
        else:
            self._cue_say("Couldn't read the screen for that click (" + (data.get("detail") or "unknown") + ").", PEACH)

    def _queue_patient(self, raw):
        """Add one 'First L' entry the same way the green check does. Returns (status, label)."""
        good, _ = parse_queue(raw)
        if not good:
            return "bad", raw
        f, i, _wf, _sk = good[0]
        label = f"{f} {i}"
        have = {(p.first.lower(), p.initial.lower()) for p in self.patients if p.status in ("waiting", "running")}
        if (f.lower(), i.lower()) in have:
            return "duplicate", label
        self.patients.append(Patient(f, i, workflow=self.quick_wf.get()))
        if self.flying:
            self.flight_ids.add(id(self.patients[-1]))
        self._save_queue()
        self._render()
        if self.flying and not self.worker_active:
            self._launch_next()
        return "added", label

    def _check_folder(self):
        msg = folder_problem(HERE)
        if not msg:
            return
        self._write_log("! " + msg.split("\n")[0])
        self.hint_lbl.configure(text="Autopilot is not running from an extracted folder. See the message window.", fg=PEACH)
        self._text_dialog("Autopilot is not set up in this folder", msg, save_name="folder_problem")

    # ---------- hands-off guard: pause when a person uses the mouse or keyboard mid-run
    def _start_guard(self):
        if handsoff is None:
            return
        cfg = self._recipe_settings()[0].get("hands_off", {})
        if cfg.get("enabled", True) is False:
            return
        self.guard = handsoff.InputGuard(lambda kind: self.msgs.put(("touched", kind)),
                                         active=lambda: self.worker_active and not self.paused,
                                         move_pixels=cfg.get("move_pixels", 80))
        ok, msg = self.guard.start()
        if not ok:
            self._write_log(f"Hands-off guard is off: {msg}")
            self.guard = None

    def _on_touched(self, kind):
        if not self.worker_active or self.paused:
            return
        try:
            PAUSE_FILE.write_text("pause", encoding="utf-8")  # the worker stops at its next action and waits
        except OSError:
            return
        self._mark_paused(kind)

    def _mark_paused(self, kind=None):
        what = {"key": "keyboard", "click": "mouse", "wheel": "mouse wheel", "move": "mouse"}.get(kind, "mouse or keyboard")
        self.paused = True
        self._paused_at = time.time()
        self.detail_buf.append(f"{time.strftime('%H:%M:%S')}  PAUSED: the {what} was used during the run")
        self.now_lbl.configure(text=f"PAUSED: you used the {what}. It carries on by itself in 1 minute, "
                                    "or press Resume (or Stop).")
        self._write_log(f"! Paused: you used the {what} while Autopilot was working.")
        self.resume_btn.pack(side="right", padx=(0, 8))
        self._pop_up()
        self.bell()

    def _resume_run(self):
        try:
            PAUSE_FILE.unlink()
        except FileNotFoundError:
            pass
        self.paused = False
        self.last_msg_t = time.time()  # the pause itself was not Autopilot being silent
        self.resume_btn.pack_forget()
        self.now_lbl.configure(text="Resumed. Please keep your hands off the mouse and keyboard.")

    def _sync_banner(self):
        """The always-on-top 'Autopilot running, don't touch' strip. Click-through, so it never blocks a click."""
        self._refresh_pill()
        want = handsoff.banner_state(self.worker_active, self.paused) if handsoff else None
        if want and want[1] == "running" and self._progress_text():
            want = (f"AUTOPILOT RUNNING  \u00B7  {self._progress_text()}  \u00B7  please don't touch the mouse or keyboard  (Esc stops)", "running")
        kind = want[1] if want else None
        if kind == self._banner_kind:
            try:   # same kind of banner: just keep its words up to date ("3 of 7 . Donna R . Activities")
                if want and self._banner_lbl is not None and self._banner_lbl.cget("text") != want[0]:
                    self._banner_lbl.configure(text=want[0])
                    self.banner.update_idletasks()
                    self.banner.geometry(f"+{max(0, (self.winfo_screenwidth() - self.banner.winfo_reqwidth()) // 2)}+0")
            except Exception:
                pass
            return
        self._banner_kind = kind
        if self.banner is not None:
            try:
                self.banner.destroy()
            except Exception:
                pass
            self.banner = None
        if not want:
            return
        try:
            b = tk.Toplevel(self)
            b.overrideredirect(True)
            b.attributes("-topmost", True)
            try:
                b.attributes("-alpha", 0.93)
            except Exception:
                pass
            self._banner_lbl = tk.Label(b, text=want[0], font=FONT_BOLD, bg=GOLD if kind == "paused" else SKY, fg=DEEP, padx=14, pady=3)
            self._banner_lbl.pack()
            b.update_idletasks()
            b.geometry(f"+{max(0, (self.winfo_screenwidth() - b.winfo_reqwidth()) // 2)}+0")
            try:  # click-through, never takes the focus
                import ctypes
                u = ctypes.windll.user32
                hwnd = u.GetParent(b.winfo_id()) or b.winfo_id()
                u.SetWindowLongW(hwnd, -20, u.GetWindowLongW(hwnd, -20) | 0x80000 | 0x20 | 0x80 | 0x8000000)
            except Exception:
                pass
            self.banner = b
        except Exception:
            self.banner = None

    # ---------- Results tab: one place to review everything before signing
    def _build_results_tab(self):
        top = tk.Frame(self.results_tab, bg=NIGHT)
        top.pack(fill="x", padx=6, pady=(8, 4))
        self.res_hint = tk.Label(top, text="Nothing has run yet.", font=FONT_SMALL, bg=NIGHT, fg=MUTED, anchor="w")
        self.res_hint.pack(side="left", fill="x", expand=True)
        ttk.Button(top, text="Clear", command=self._clear_results).pack(side="right", padx=(6, 0))
        ttk.Button(top, text="Copy", command=self._copy_results).pack(side="right")
        ttk.Button(top, text="Audit log", command=lambda: self.res_hint.configure(text=self._open_path(AUDIT_DIR))).pack(side="right", padx=(0, 6))
        ttk.Button(top, text="Today's summary", command=self._daily_summary).pack(side="right", padx=(0, 6))
        wrap = tk.Frame(self.results_tab, bg=LINE, padx=1, pady=1)
        wrap.pack(fill="both", expand=True, padx=6, pady=(0, 6))
        self.res_tree = ttk.Treeview(wrap, columns=("time", "patient", "result", "why"), show="headings", selectmode="browse")
        for col, text, width, stretch in (("time", "Time", 50, False), ("patient", "Patient", 110, False),
                                          ("result", "Result", 70, False), ("why", "Why", 300, True)):
            self.res_tree.heading(col, text=text, anchor="w")
            self.res_tree.column(col, width=width, minwidth=40, stretch=stretch, anchor="w")
        for st, color in (("Done", TEAL), ("Co-signed", TEAL), ("Check", GOLD), ("Not signed", PEACH), ("Skipped", PEACH),
                          ("Not found", PEACH), ("Not run", MUTED)):
            self.res_tree.tag_configure(st, foreground=color)
        sb = ttk.Scrollbar(wrap, orient="vertical", command=self.res_tree.yview)
        self.res_tree.configure(yscrollcommand=sb.set)
        self.res_tree.pack(side="left", fill="both", expand=True)
        sb.pack(side="right", fill="y")
        self.res_tree.bind("<Double-1>", self._show_result)

    def _add_result(self, label, status, why=""):
        word = RESULT_STATES.get(status, status)
        when = time.strftime("%H:%M")
        self.results.append((when, label, word, why or ""))
        self._save_history()
        self.res_tree.insert("", "end", values=(when, label, word, self._wrap(why or "", 60)), tags=(word,))
        kids = self.res_tree.get_children()
        if kids:
            self.res_tree.see(kids[-1])
        self._refresh_results_label()

    def _results_counts(self):
        counts = {}
        for _, _, word, _ in self.results:
            counts[word] = counts.get(word, 0) + 1
        return counts

    def _refresh_results_label(self):
        c = self._results_counts()
        text = ", ".join(f"{c[w]} {w}" for w in RESULT_ORDER if c.get(w)) or "Nothing has run yet."
        self.res_hint.configure(text=text + ("   (double-click a row to read it all)" if self.results else ""),
                                fg=GOLD if c.get("Check") or c.get("Skipped") or c.get("Not signed") else
                                (TEAL if c.get("Done") or c.get("Co-signed") else MUTED))
        n = len(self.results)
        self.tabs.tab(self.results_tab, text=f"Results ({n})" if n else "Results")

    def _show_result(self, _=None):
        sel = self.res_tree.selection()
        if not sel:
            return
        when, label, word, why = self.results[self.res_tree.index(sel[0])]
        self._text_dialog("Result", f"{when}   {label}   {word}\n\n{why or '(nothing more to say)'}", save_name="result_report")

    def _copy_results(self):
        text = self._results_counts() and ", ".join(f"{n} {w}" for w, n in self._results_counts().items()) + "\n" or "No results yet.\n"
        text += "\n".join(f"{w}\t{p}\t{r}\t{y}" for w, p, r, y in self.results)
        self.res_hint.configure(text=self._copy_text(text, "results"), fg=TEAL)

    def _clear_results(self):
        self.results = []
        self._save_history()
        self.res_tree.delete(*self.res_tree.get_children())
        self._refresh_results_label()

    # ---------- Queue all drafts: read the sign-off list and queue everyone on it
    def _queue_all_drafts(self):
        if self.worker_active or self.flying:
            self.hint_lbl.configure(text="Stop the run first, then queue the drafts.", fg=PEACH)
            return
        settings, _ = self._recipe_settings()
        qa = settings.get("queue_all", {})
        days = qa.get("days", 0)
        self.drafts_btn.configure(state="disabled")
        self.hint_lbl.configure(text="Reading the sign-off list in Raintree. Please don't touch the mouse or keyboard for a few seconds.",
                                fg=SKY)
        threading.Thread(target=self._drafts_read, args=(days, settings.get("cue", {}).get("letters", 1)), daemon=True).start()

    def _drafts_read(self, days, letters):
        cmd = [python_for_worker(), str(HERE / "autopilot.py"), "list-drafts", "--recipe", str(RECIPE),
               "--days", str(days), "--letters", str(letters)]
        try:
            r = subprocess.run(cmd, cwd=str(HERE), capture_output=True, text=True, encoding="utf-8", timeout=300,
                               creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            lines = [ln for ln in (r.stdout or "").splitlines() if ln.strip().startswith("{")]
            data = json.loads(lines[-1]) if lines else {"ok": False, "detail": "no answer"}
        except Exception as e:
            data = {"ok": False, "detail": str(e)[:120]}
        self.msgs.put(("drafts_result", data))

    def _drafts_done(self, data):
        self.drafts_btn.configure(state="normal")
        if not data.get("ok"):
            self.hint_lbl.configure(text="Couldn't read the sign-off list (" + (data.get("detail") or "unknown")
                                         + "). Open Raintree and try again.", fg=PEACH)
            return
        added = dup = 0
        multi = []
        for d in data.get("drafts", []):
            status, _label = self._queue_patient(d["entry"])
            added += status == "added"
            dup += status == "duplicate"
            if d.get("count", 1) > 1:
                multi.append(d["entry"])
        if not data.get("drafts"):
            msg = "No Daily Note drafts were found for that date range."
            color = GOLD
        else:
            msg = f"Queued {added} patient(s) from the sign-off list"
            msg += f"; {dup} already in the queue" if dup else ""
            msg += f"; {data['other_days']} draft(s) from other dates left out" if data.get("other_days") else ""
            msg += ". " + ("More than one draft for " + ", ".join(multi) + ": queued once (run again for the next). " if multi else "")
            msg += "Check the list, then press Start."
            color = TEAL
        self._cue_say(msg, color, beep=bool(added))

    # ---------- Check setup: look at the screen and report, change nothing
    def _check_setup(self):
        if self.worker_active:
            return
        self.setup_btn.configure(state="disabled")
        self.now_lbl.configure(text="Check setup: switch to Raintree now and show the screen you want checked. Reading in 7 seconds...")
        threading.Thread(target=self._selfcheck_read, daemon=True).start()

    def _selfcheck_read(self):
        cmd = [python_for_worker(), str(HERE / "autopilot.py"), "self-check", "--recipe", str(RECIPE), "--delay", "7"]
        try:
            r = subprocess.run(cmd, cwd=str(HERE), capture_output=True, text=True, encoding="utf-8", timeout=180,
                               creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            text = (r.stdout or "").strip() or (r.stderr or "").strip()[-600:] or "No answer."
        except Exception as e:
            text = f"The check could not run: {e}"
        self.msgs.put(("selfcheck_result", text))

    def _show_selfcheck(self, text):
        self.setup_btn.configure(state="normal")
        self.now_lbl.configure(text="Check setup finished. Nothing was changed.")
        self._text_dialog("Check setup", text + "\n\nTip: run this on the schedule, on an open note (Charges tab) and on the save page to check each screen.",
                          save_name="check_setup_report")

    # ---------- screen check at startup
    def _screen_check(self):
        threading.Thread(target=self._screen_read, daemon=True).start()

    def _screen_read(self):
        cmd = [python_for_worker(), str(HERE / "autopilot.py"), "screen-check", "--recipe", str(RECIPE)]
        try:
            r = subprocess.run(cmd, cwd=str(HERE), capture_output=True, text=True, encoding="utf-8", timeout=60,
                               creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            lines = [ln for ln in (r.stdout or "").splitlines() if ln.strip().startswith("{")]
            self.msgs.put(("screen_result", json.loads(lines[-1]) if lines else {}))
        except Exception:
            pass

    def _screen_done(self, rep):
        for w in rep.get("warnings", []):
            self._write_log("! " + w)
        if rep.get("warnings"):
            self.hint_lbl.configure(text=rep["warnings"][0], fg=PEACH)

    # ---------- Errors tab
    def _build_errors_tab(self):
        top = tk.Frame(self.errors_tab, bg=NIGHT)
        top.pack(fill="x", padx=6, pady=(8, 4))
        self.err_hint = tk.Label(top, text="Nothing has gotten stuck.", font=FONT_SMALL, bg=NIGHT, fg=MUTED, anchor="w")
        self.err_hint.pack(side="left", fill="x", expand=True)
        ttk.Button(top, text="Clear", command=self._clear_errors).pack(side="right", padx=(6, 0))
        ttk.Button(top, text="Copy", command=self._copy_errors).pack(side="right")
        ttk.Button(top, text="Screenshots", command=self._open_shots).pack(side="right", padx=(0, 6))
        wrap = tk.Frame(self.errors_tab, bg=LINE, padx=1, pady=1)
        wrap.pack(fill="both", expand=True, padx=6, pady=(0, 6))
        self.err_tree = ttk.Treeview(wrap, columns=("time", "patient", "error"), show="headings", selectmode="browse")
        for col, text, width, stretch in (("time", "Time", 56, False), ("patient", "Patient", 130, False),
                                          ("error", "Error detected", 360, True)):
            self.err_tree.heading(col, text=text, anchor="w")
            self.err_tree.column(col, width=width, minwidth=50, stretch=stretch, anchor="w")
        sb = ttk.Scrollbar(wrap, orient="vertical", command=self.err_tree.yview)
        self.err_tree.configure(yscrollcommand=sb.set)
        self.err_tree.pack(side="left", fill="both", expand=True)
        sb.pack(side="right", fill="y")
        self.err_tree.bind("<Double-1>", self._show_error)

    # ---------- History tab and logbook (update 54)
    def _mask(self, text):
        names = list(self.patients) + ([self.current_patient] if self.current_patient else [])
        return mask_first_names(str(text or ""), names)

    def _log_event(self, kind, result, summary="", who="", lines=None):
        """One record in today's logbook (logbook/YYYY-MM-DD.jsonl, kept 7 days). Names are masked as it is written;
        a note that finished properly is kept only as a count, with no name and no details."""
        rec = {"time": time.strftime("%H:%M:%S"), "kind": kind, "who": self._mask(who), "result": result,
               "summary": self._mask(summary), "lines": [self._mask(x) for x in (lines or [])],
               "version": APP_VERSION}
        try:
            LOGBOOK_DIR.mkdir(exist_ok=True)
            with open(LOGBOOK_DIR / f"{time.strftime('%Y-%m-%d')}.jsonl", "a", encoding="utf-8") as fh:
                fh.write(json.dumps(rec) + "\n")
            cutoff = time.time() - LOGBOOK_KEEP_DAYS * 86400
            for f in LOGBOOK_DIR.glob("*.jsonl"):
                if f.stat().st_mtime < cutoff:
                    f.unlink()
        except Exception:
            pass
        if getattr(self, "hist_tree", None) is None:
            return rec
        try:
            today = time.strftime("%Y-%m-%d")
            if getattr(self, "_hist_today", today) != today and self.hist_day.get() == self._hist_today:
                self.hist_day.set(today)   # past midnight: the tab moves on to the new day by itself
                self._hist_today = today
                self._refresh_history_days()
                self._load_history_view()
            elif self.hist_day.get() in ("", today):
                self._hist_today = today
                self._history_insert(rec, top=True)
                self._refresh_history_days()
        except Exception:
            pass
        return rec

    @staticmethod
    def _read_logbook(day):
        out = []
        try:
            for ln in (LOGBOOK_DIR / f"{day}.jsonl").read_text(encoding="utf-8").splitlines():
                try:
                    out.append(json.loads(ln))
                except ValueError:
                    pass
        except OSError:
            pass
        return out

    PROBLEM_RESULTS = {"Check", "Skipped", "Not found", "Not run", "Stuck", "Freeze recorded", "Ended early",
                       "Problems", "Crashed"}

    def _is_problem(self, rec):
        return rec.get("result") in self.PROBLEM_RESULTS or bool(rec.get("lines"))

    def _build_history_tab(self):
        top = tk.Frame(self.history_tab, bg=NIGHT)
        top.pack(fill="x", padx=6, pady=(8, 4))
        self.hist_day = tk.StringVar(value=time.strftime("%Y-%m-%d"))
        self.hist_show = tk.StringVar(value="Problems")
        self.hist_day_box = ttk.Combobox(top, textvariable=self.hist_day, width=11, state="readonly")
        self.hist_day_box.pack(side="left")
        self.hist_day_box.bind("<<ComboboxSelected>>", lambda e: self._load_history_view())
        show = ttk.Combobox(top, textvariable=self.hist_show, values=("Problems", "Everything"), width=11, state="readonly")
        show.pack(side="left", padx=(6, 0))
        show.bind("<<ComboboxSelected>>", lambda e: self._load_history_view())
        ttk.Button(top, text="Report a problem", command=self._report_problem).pack(side="right")
        ttk.Button(top, text="Copy", command=self._copy_history).pack(side="right", padx=(0, 6))
        self.hist_hint = tk.Label(self.history_tab, text="", font=FONT_SMALL, bg=NIGHT, fg=MUTED, anchor="w")
        self.hist_hint.pack(fill="x", padx=8)
        wrap = tk.Frame(self.history_tab, bg=LINE, padx=1, pady=1)
        wrap.pack(fill="both", expand=True, padx=6, pady=(2, 6))
        self.hist_tree = ttk.Treeview(wrap, columns=("time", "what", "who", "result", "summary"), show="headings",
                                      selectmode="browse")
        for col, text, width, stretch in (("time", "Time", 60, False), ("what", "What", 64, False), ("who", "Patient", 90, False),
                                          ("result", "Result", 86, False), ("summary", "Summary", 300, True)):
            self.hist_tree.heading(col, text=text, anchor="w")
            self.hist_tree.column(col, width=width, minwidth=40, stretch=stretch, anchor="w")
        sb = ttk.Scrollbar(wrap, orient="vertical", command=self.hist_tree.yview)
        self.hist_tree.configure(yscrollcommand=sb.set)
        self.hist_tree.pack(side="left", fill="both", expand=True)
        sb.pack(side="right", fill="y")
        self.hist_tree.bind("<Double-1>", self._show_history_item)
        self._hist_recs = {}
        self._hist_today = time.strftime("%Y-%m-%d")
        self._refresh_history_days()
        self._load_history_view()
        self.tabs.bind("<<NotebookTabChanged>>", lambda e: self._history_tab_opened(), add="+")

    def _history_tab_opened(self):
        """Opening the History tab after midnight shows the new day."""
        try:
            if self.tabs.select() != str(self.history_tab):
                return
            today = time.strftime("%Y-%m-%d")
            if self.hist_day.get() == self._hist_today and today != self._hist_today:
                self.hist_day.set(today)
                self._hist_today = today
            self._refresh_history_days()
            self._load_history_view()
        except Exception:
            pass

    WHAT = {"note": "Note", "cosign": "Co-Sign", "stuck": "Stuck", "freeze": "Freeze", "app": "Autopilot"}

    def _history_insert(self, rec, top=False):
        if self.hist_show.get() == "Problems" and not self._is_problem(rec):
            return
        iid = self.hist_tree.insert("", 0 if top else "end", values=(
            rec.get("time", ""), self.WHAT.get(rec.get("kind"), rec.get("kind", "")), rec.get("who", ""),
            rec.get("result", ""), self._wrap(rec.get("summary", ""), 70)))
        self._hist_recs[iid] = rec

    def _refresh_history_days(self):
        try:
            days = sorted({f.stem for f in LOGBOOK_DIR.glob("*.jsonl")} | {time.strftime("%Y-%m-%d")}, reverse=True)
            self.hist_day_box.configure(values=days)
        except Exception:
            pass

    def _load_history_view(self):
        self.hist_tree.delete(*self.hist_tree.get_children())
        self._hist_recs = {}
        recs = self._read_logbook(self.hist_day.get())
        for rec in reversed(recs):
            self._history_insert(rec)
        probs = sum(1 for r in recs if self._is_problem(r))
        done = sum(1 for r in recs if r.get("kind") == "note" and r.get("result") == "Done")
        self.hist_hint.configure(
            text=f"{self.hist_day.get()}: {done} note(s) finished properly, {probs} problem(s). Double-click a row for "
                 f"its step-by-step record. Kept {LOGBOOK_KEEP_DAYS} days on this PC; names are masked.")

    def _record_text(self, rec):
        head = (f"{rec.get('time', '')}  {self.WHAT.get(rec.get('kind'), rec.get('kind', ''))}"
                + (f"  {rec['who']}" if rec.get("who") else "") + f"  {rec.get('result', '')}  (update {rec.get('version', '?')})")
        return "\n".join([head, rec.get("summary", "")] + ([""] + rec["lines"] if rec.get("lines") else []))

    def _show_history_item(self, _e=None):
        sel = self.hist_tree.selection()
        rec = self._hist_recs.get(sel[0]) if sel else None
        if rec:
            self._text_dialog("History", self._record_text(rec), save_name="history_item")

    def _copy_history(self):
        recs = [self._hist_recs[i] for i in self.hist_tree.get_children() if i in self._hist_recs]
        text = "\n\n".join(self._record_text(r) for r in recs) or (
            "Nothing recorded for this day" + (" (with 'Problems' chosen; try 'Everything')" if self.hist_show.get() == "Problems" else "")
            + ". History records runs from update 54 on.")
        self.hist_hint.configure(text=self._copy_text(f"Autopilot history {self.hist_day.get()} (update {APP_VERSION})\n\n" + text,
                                                      "history_copy"), fg=TEAL)

    def _report_problem(self):
        """One file with everything needed to find a problem, ready to attach in the chat. Never includes the
        failure screenshots (they show patient information) or the Co-Sign PIN."""
        import zipfile
        stamp = time.strftime("%Y-%m-%d_%H%M")
        try:
            REPORTS_DIR.mkdir(exist_ok=True)
            path = REPORTS_DIR / f"Autopilot-report-{stamp}.zip"
            with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as z:
                days = sorted(f.stem for f in LOGBOOK_DIR.glob("*.jsonl")) if LOGBOOK_DIR.exists() else []
                story = []
                for d in reversed(days):
                    recs = self._read_logbook(d)
                    story.append(f"===== {d} =====")
                    story += [self._record_text(r) + "\n" for r in reversed(recs)]
                    z.writestr(f"logbook/{d}.jsonl", (LOGBOOK_DIR / f"{d}.jsonl").read_text(encoding="utf-8"))
                z.writestr("history.txt", "\n".join(story) or "The logbook is empty.")
                for name, limit in (("hang_report.txt", 200_000), ("autopilot.log", 400_000), ("diagnose_report.txt", 100_000),
                                    ("ui_windows.json", 10_000)):
                    f = HERE / name
                    if f.exists():
                        data = f.read_bytes()[-limit:].decode("utf-8", "replace")
                        z.writestr(name, self._mask(data))
                try:
                    st = json.loads((HERE / "settings.local.json").read_text(encoding="utf-8"))
                    if isinstance(st.get("settings", {}).get("cosign"), dict) and "pin" in st["settings"]["cosign"]:
                        st["settings"]["cosign"]["pin"] = "(hidden)"
                    z.writestr("settings.local.json", json.dumps(st, indent=2))
                except Exception:
                    pass
                try:
                    live = self.log.get("1.0", "end")
                except Exception:
                    live = ""
                z.writestr("log_panel.txt", self._mask(live))
                import platform
                z.writestr("info.txt", f"Autopilot update {APP_VERSION}\nMade {time.strftime('%Y-%m-%d %H:%M:%S')}\n"
                                       f"Windows {platform.platform()}\nPython {sys.version.split()[0]}\n"
                                       f"Screen {self.winfo_screenwidth()}x{self.winfo_screenheight()} (as the window sees it)\n")
            self._log_event("app", "Report made", f"Saved {path.name}")
            try:
                os.startfile(str(REPORTS_DIR))
            except Exception:
                pass
            self.hist_hint.configure(text=f"Saved {path.name} in the reports folder (now open). Attach it in the chat. "
                                          "Screenshots aren't included: attach those yourself if you want.", fg=TEAL)
        except Exception as e:
            self.hist_hint.configure(text=f"Couldn't make the report: {e}", fg=GOLD)

    def _hang_size(self):
        try:
            return HANG_FILE.stat().st_size
        except OSError:
            return 0

    def _note_freeze(self):
        """If the freeze recorder wrote anything during this run, keep it in the logbook (code locations only)."""
        start = getattr(self, "_hang_mark", None)
        if start is None:
            return
        self._hang_mark = None
        now = self._hang_size()
        if now <= start:
            return
        try:
            with open(HANG_FILE, "rb") as fh:
                fh.seek(start)
                new = fh.read(30_000).decode("utf-8", "replace")
        except OSError:
            return
        lines = [ln for ln in new.splitlines() if ln.strip()]
        if any("Timeout" in ln or "Fatal" in ln or "File " in ln for ln in lines):
            self._log_event("freeze", "Freeze recorded", "Autopilot froze or crashed; where it was in its own code is "
                            "below (code locations only)", lines=lines[:200])

    def _add_error(self, patient, error, when=None):
        when = when or time.strftime("%H:%M")
        patient = patient or (self.current_patient.label if self.current_patient else "(no patient yet)")
        self.errors.insert(0, (when, patient, error))
        self.err_tree.insert("", 0, values=(when, patient, self._wrap(error)))
        self._refresh_errors_label()
        self._write_log(f"! {patient}: {error}")
        self._log_event("stuck", "Stuck", error, who=patient)
        self.bell()
        if self.worker_active or self.flying:
            # Update 50: in update 49 this opened the big panel over Raintree in the middle of the run, and the
            # rest of the patients were run with Raintree half covered. Now the count goes up on the Errors tab
            # and the panel only opens once nothing is running.
            self._errors_waiting = True
            self.now_lbl.configure(text=f"{patient}: stuck, moved on. The details are in the Errors tab.")
            if not self.worker_active:
                self._show_waiting_errors()
            return
        if not self.expanded:
            self._toggle_expand()
        self.tabs.select(self.errors_tab)
        self._pop_up()

    def _show_waiting_errors(self):
        """Nothing is running now: open the panel on the Errors tab if anything got stuck meanwhile,
        and reopen the panel if it was open before the patient started."""
        if self.worker_active:
            return
        if self._reexpand and not self.expanded:
            self._toggle_expand()
        self._reexpand = False
        if self._errors_waiting:
            self._errors_waiting = False
            if not self.expanded:
                self._toggle_expand()
            self.tabs.select(self.errors_tab)
            self._pop_up()

    # ---------- keep Autopilot out of the way of the screen reader and of Autopilot's own clicks (update 50)
    def _check_files_match(self):
        """All of Autopilot's main files must come from the same update. When Windows is told to 'Skip' files with
        the same name while extracting an update, only the new files arrive and the old ones stay, and Autopilot
        then runs a mix of two updates (update 60)."""
        found = {}
        for name, rx in (("autopilot.py", r'^APP_VERSION = "(\d+)"'), ("cosign.py", r'^COSIGN_VERSION = "(\d+)"')):
            try:
                m = re.search(rx, (HERE / name).read_text(encoding="utf-8"), re.M)
                found[name] = m.group(1) if m else "older"
            except OSError:
                found[name] = "missing"
        wrong = {k: v for k, v in found.items() if v != APP_VERSION}
        if not wrong:
            return
        text = ("Some Autopilot files are from a different update than this window (update " + APP_VERSION + "): "
                + ", ".join(f"{k} is {'update ' + v if v.isdigit() else v}" for k, v in wrong.items())
                + ". This happens when Windows 'skips' files while extracting an update. Close Autopilot, extract the "
                  "ZIP again and choose 'Replace the files in the destination'.")
        self._write_log(text)
        self._log_event("app", "Files don't match", text)
        try:
            import ctypes
            ctypes.windll.user32.MessageBoxW(None, text, "Raintree Autopilot", 0x30)
        except Exception:
            pass

    def _toplevel_hwnd(self, win):
        import ctypes
        try:
            return int(ctypes.windll.user32.GetParent(win.winfo_id()) or win.winfo_id())
        except Exception:
            return None

    def _make_layered(self):
        """A see-through-capable window (99% opaque, no visible difference), so that when Autopilot has to click
        a spot under the bar it can let that one click through to Raintree."""
        if sys.platform != "win32":
            return
        try:
            self.attributes("-alpha", 0.99)
        except Exception:
            pass

    @staticmethod
    def _grab_rect(h):
        """A picture of what the screen shows where window h is (None if it can't be taken)."""
        try:
            import ctypes
            from ctypes import wintypes
            from PIL import ImageGrab
            r = physical_rect(h)
            if r is None or r[2] - r[0] < 8 or r[3] - r[1] < 8:
                return None
            return ImageGrab.grab(bbox=r, all_screens=True).convert("L")
        except Exception:
            return None

    def _write_ui_state(self, excluded):
        try:
            tmp = HERE / "ui_windows.tmp"
            tmp.write_text(json.dumps({"pid": os.getpid(), "excluded": list(excluded),
                                       "time": time.strftime("%H:%M:%S")}), encoding="utf-8")
            os.replace(tmp, HERE / "ui_windows.json")
        except Exception:
            pass

    def _sync_capture(self):
        """While a patient runs, Autopilot's bar and banner are left out of screen pictures, so Autopilot reads
        Raintree underneath them and never its own words. Each window is checked: a picture taken before and
        after must differ, or that window doesn't count as hidden. ui_windows.json tells the worker which windows
        are hidden; the worker masks out the rest (it never reads them as Raintree)."""
        if sys.platform != "win32":
            return
        want = bool(self.worker_active)
        hwnds = tuple(h for h in (self._toplevel_hwnd(w) for w in (self, self.banner) if w is not None) if h)
        if want == self._capture_on and hwnds == self._capture_hwnds:
            return
        import ctypes
        u = ctypes.windll.user32
        self._capture_on, self._capture_hwnds = want, hwnds
        self._write_ui_state([])  # until checked, the worker masks every Autopilot window (the safe side)
        if not want:
            for h in hwnds:
                try:
                    u.SetWindowDisplayAffinity(h, 0)
                except Exception:
                    pass
            return
        before = {h: self._grab_rect(h) for h in hwnds}
        tried = []
        for h in hwnds:
            try:
                if u.SetWindowDisplayAffinity(h, 0x11):   # WDA_EXCLUDEFROMCAPTURE (Windows 10 2004 and later)
                    tried.append(h)
            except Exception:
                pass
        self.after(250, lambda: self._verify_capture(hwnds, tried, before))

    def _verify_capture(self, hwnds, tried, before):
        if self._capture_hwnds != hwnds or not self._capture_on:
            return  # things changed meanwhile: the next sync handles it
        ok = []
        try:
            from PIL import ImageChops, ImageStat
            for h in tried:
                a, b = before.get(h), self._grab_rect(h)
                if a is not None and b is not None and a.size == b.size and \
                        ImageStat.Stat(ImageChops.difference(a, b)).mean[0] > 1.0:
                    ok.append(h)   # the picture changed: Raintree now shows where the bar is
        except Exception:
            ok = []
        self._write_ui_state(ok)
        main = self._toplevel_hwnd(self)
        if main and main not in ok and not self._capture_warned:
            # Update 52: the bar stays where it is (update 50/51 minimized it here, which also hid Autopilot's
            # questions and the Resume button). Autopilot simply ignores whatever is under the bar instead.
            self._capture_warned = True
            self._write_log("Note: Windows didn't hide the Autopilot bar from screen reading, so Autopilot ignores "
                            "the part of Raintree under the bar. Drag the bar off anything Autopilot needs.")

    @staticmethod
    def _wrap(text, width=70):
        out, line = [], ""
        for word in str(text).split():
            if len(line) + len(word) + 1 > width:
                out.append(line)
                line = word
            else:
                line = (line + " " + word).strip()
        out.append(line)
        return "\n".join(out[:2]) + ("..." if len(out) > 2 else "")

    def _refresh_errors_label(self):
        n = len(self.errors)
        self.tabs.tab(self.errors_tab, text=f"Errors ({n})" if n else "Errors")
        self.err_hint.configure(text=f"{n} stuck {'event' if n == 1 else 'events'}. Double-click one to read it all."
                                if n else "Nothing has gotten stuck.", fg=GOLD if n else MUTED)

    def _show_error(self, _=None):
        sel = self.err_tree.selection()
        if not sel:
            return
        when, patient, error = self.errors[self.err_tree.index(sel[0])]
        idx = next((i for i, p in enumerate(self.patients) if p.label == patient and p.status in FINISHED_STATES), None)
        extra = [("Requeue this patient", lambda status, i=idx: (self._requeue_click(i), status.configure(text="Requeued.")))] if idx is not None else []
        self._text_dialog("Error detected", f"{when}   {patient}\n\n{plain_reason(error)}\n\nDetails: {error}", extra=extra, save_name="error_report")

    def _open_shots(self):
        """Failure screenshots show patient information: they stay in this folder and are deleted after a few days."""
        try:
            SHOTS_DIR.mkdir(exist_ok=True)
            os.startfile(str(SHOTS_DIR))  # Windows
        except Exception:
            self.err_hint.configure(text=f"Screenshots are in {SHOTS_DIR}", fg=GOLD)

    def _copy_errors(self):
        text = "\n".join(f"{w}\t{p}\t{e}" for w, p, e in reversed(self.errors)) or "No errors."
        self.err_hint.configure(text=self._copy_text(text, "errors"), fg=TEAL)

    def _clear_errors(self):
        self.errors = []
        self.err_tree.delete(*self.err_tree.get_children())
        self._refresh_errors_label()

    # ---------- placeholder helpers
    def _set_placeholder(self):
        self.entry.delete(0, "end")
        self.entry.insert(0, self._placeholder)
        self.entry.configure(fg=MUTED)
        self._has_ph = True

    def _clear_placeholder(self, _=None):
        if getattr(self, "_has_ph", False):
            self.entry.delete(0, "end")
            self.entry.configure(fg=INK)
            self._has_ph = False

    def _restore_placeholder(self, _=None):
        if not self.entry.get().strip():
            self._set_placeholder()

    def _toggle_quick_wf(self):
        """The workflow button on the bar opens a short list: 1: Note, 2: Note + charges, or Co-Sign."""
        if self.flying:
            self._cue_say("Stop the run first, then change the workflow.", PEACH)
            return
        m = tk.Menu(self, tearoff=0, bg=PANEL, fg=INK, activebackground=PANEL_HI, activeforeground=GOLD, font=FONT_SMALL)
        m.add_command(label="1: Note", command=lambda: self._pick_workflow(1))
        m.add_command(label="2: Note + charges", command=lambda: self._pick_workflow(2))
        m.add_separator()
        m.add_command(label="Co-Sign: sign off the notes I ticked in Raintree", command=lambda: self._pick_workflow("cosign"))
        try:
            m.tk_popup(self.wf_btn.winfo_rootx(), self.wf_btn.winfo_rooty() + self.wf_btn.winfo_height())
        finally:
            m.grab_release()

    def _pick_workflow(self, choice):
        if choice == "cosign":
            self.cosign_on = True
            self.wf_btn.configure(text=COSIGN_LABEL, fg=GOLD, bg=PANEL_HI)
            self.hint_lbl.configure(text="Co-Sign: tick the notes in Raintree's Draft Clinical Documents, then press the plane. "
                                         "You'll be asked once before anything is signed.", fg=GOLD)
            self.now_lbl.configure(text="Co-Sign chosen: tick the notes in Raintree, then press \u2708.")
            return
        self.cosign_on = False
        self.quick_wf.set(choice)
        self.wf_btn.configure(text="2: +Chg" if choice == 2 else "1: Note", fg=GOLD if choice == 2 else MUTED, bg=PANEL)
        self.hint_lbl.configure(text="Green \u2713 adds checked-in patient | Flight \u2708 runs continuously off Dashboard Sign-Off | Red \u25A0 stops.",
                                fg=MUTED)
        self.now_lbl.configure(text="Idle \u2014 Sign-Off page ready.")

    def _ui_titlebar(self):
        """True if the settings ask for the normal Windows title bar (settings > ui > title_bar). Default: no title bar."""
        try:
            return bool(self._recipe_settings()[0].get("ui", {}).get("title_bar", False))
        except Exception:
            return False

    def _hide_titlebar(self):
        """Take off the Windows title bar (the header with the name and the minimize / maximize / close icons).
        The bar's own buttons replace it. The window keeps its taskbar button, so it still minimizes and Alt+Tab finds it."""
        self.titlebar_hidden = False
        if sys.platform != "win32" or self._ui_titlebar():
            return
        try:
            import ctypes
            from ctypes import wintypes
            u = ctypes.windll.user32
            u.GetParent.argtypes = [wintypes.HWND]
            u.GetParent.restype = wintypes.HWND
            u.GetWindowLongW.argtypes = [wintypes.HWND, ctypes.c_int]
            u.GetWindowLongW.restype = ctypes.c_long
            u.SetWindowLongW.argtypes = [wintypes.HWND, ctypes.c_int, ctypes.c_long]
            u.SetWindowPos.argtypes = [wintypes.HWND, wintypes.HWND, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, wintypes.UINT]
            hwnd = u.GetParent(self.winfo_id()) or self.winfo_id()
            style = u.GetWindowLongW(hwnd, -16)                      # GWL_STYLE
            u.SetWindowLongW(hwnd, -16, style & ~0x00C00000)         # WS_CAPTION: the title bar and its border
            u.SetWindowPos(hwnd, None, 0, 0, 0, 0, 0x0001 | 0x0002 | 0x0004 | 0x0020)   # NOSIZE | NOMOVE | NOZORDER | FRAMECHANGED
            self.titlebar_hidden = True
        except Exception:
            self.titlebar_hidden = False    # if Windows refuses, the normal title bar simply stays

    def _drag_start(self, e):
        self._drag = (e.x_root - self.winfo_x(), e.y_root - self.winfo_y())

    def _drag_move(self, e):
        if self._drag:
            self.geometry(f"+{e.x_root - self._drag[0]}+{e.y_root - self._drag[1]}")

    def _toggle_expand(self):
        self.update_idletasks()
        w = self.winfo_width()
        x, y = self.winfo_x(), self.winfo_y()
        if not self.expanded:
            self.drawer.pack(side="top", fill="both", expand=True)
            self.expanded = True
            self.expand_btn.configure(text="\u25B4 Collapse")
            self.minsize(680, 280)
            self.geometry(f"{w}x{max(self._expanded_h, 360)}+{x}+{y}")
        else:
            self._expanded_h = self.winfo_height()
            self.drawer.pack_forget()
            self.expanded = False
            self.expand_btn.configure(text="\u25BE Expand")
            self.minsize(680, self.BAR_HEIGHT + 2)
            self.geometry(f"{w}x{self.BAR_HEIGHT + 2}+{x}+{y}")

    def _toggle_details(self):
        self.details_open = not self.details_open
        if self.details_open:
            self.log.pack(fill="both", expand=False, padx=12, pady=(0, 8))
            self.details_btn.configure(text="Hide log")
            self.log_header.configure(text="\u25BE Log (click to close)")
        else:
            self.log.pack_forget()
            self.details_btn.configure(text="Show log")
            self.log_header.configure(text="\u25B8 Log (click to open)")
        self._save_ui(log_open=self.details_open)

    # ---------- detailed record per patient (update 50): only failed notes keep theirs
    FAILED_DIR = HERE / "failed_notes"
    FAILED_KEEP_DAYS = 3

    def _start_details(self, p):
        self.detail_buf = []
        self.detail_who = p.label if p else "?"
        try:
            self.log.mark_set("patient_start", "end-1c")
            self.log.mark_gravity("patient_start", "left")
        except Exception:
            pass

    def _close_details(self, p, st, msg):
        """A note that saved and exited properly: its lines are erased from the log panel and nothing about it
        is kept. Any other result: its full step-by-step record is added to the panel and saved (first names
        masked) in failed_notes, which keeps the last 3 days."""
        who = (p.label if p else None) or self.detail_who or "?"
        lines, self.detail_buf, self.detail_who = self.detail_buf, [], None
        if st in ("done", "found") and msg in ("", "finished", "found"):
            self._log_event("note", RESULT_STATES.get(st, st), "Saved and exited")   # a count only: no name, no details
            try:
                self.log.configure(state="normal")
                self.log.delete("patient_start", "end")
                self.log.configure(state="disabled")
            except Exception:
                pass
            self._write_log(f"\u2713 {who}: {RESULT_STATES.get(st, st)} - saved and exited. (Its details were cleared.)")
            return
        head = f"---- Details: {who} - {RESULT_STATES.get(st, st)} ----"
        block = [head, f"Why: {msg or 'no reason given'}"] + (lines or ["(no step record: Autopilot never got to the first step)"])
        block.append("-" * len(head))
        self._write_log("\n".join(block))
        self._save_failed(block)
        self._log_event("note", RESULT_STATES.get(st, st), msg or "no reason given", who=who, lines=lines)

    def _save_failed(self, block):
        try:
            self.FAILED_DIR.mkdir(exist_ok=True)
            cutoff = time.time() - self.FAILED_KEEP_DAYS * 86400
            for f in self.FAILED_DIR.glob("*.txt"):
                if f.stat().st_mtime < cutoff:
                    f.unlink()
            names = list(self.patients) + ([self.current_patient] if self.current_patient else [])
            text = mask_first_names("\n".join(block), names)
            with open(self.FAILED_DIR / f"{time.strftime('%Y-%m-%d')}.txt", "a", encoding="utf-8") as fh:
                fh.write(f"[{time.strftime('%H:%M:%S')}, update {APP_VERSION}]\n{text}\n\n")
        except Exception as e:
            self._write_log(f"(the details could not be saved: {e})")

    def _write_log(self, text):
        self.log.configure(state="normal")
        self.log.insert("end", text.rstrip() + "\n")
        self.log.see("end")
        self.log.configure(state="disabled")

    # ---------- queue management
    def _load_queue(self):
        if QUEUE_FILE.exists():
            good, _ = parse_queue(QUEUE_FILE.read_text(encoding="utf-8"))
            self.patients = [Patient(f, i, workflow=wf, skip=sk) for f, i, wf, sk in good]
        self._render()

    def _save_queue(self):
        keep = [p.label + (" (2)" if p.workflow == 2 else "") + (skip_tag(p.skip) if p.skip_on else "")
                for p in self.patients if p.status not in ("done", "check")]
        head = "# One patient per line: first name and last initial, e.g. Donna R\n"
        QUEUE_FILE.write_text(head + "\n".join(keep) + ("\n" if keep else ""), encoding="utf-8")

    def _update_badge(self):
        waiting = sum(1 for p in self.patients if p.status == "waiting")
        if self.flying:
            text = self._progress_text() or f"\u2708 Waiting ({waiting})"
            self.badge_lbl.configure(text=text, fg=SKY if self.worker_active else TEAL)
        else:
            self.badge_lbl.configure(text=f"{waiting} queued", fg=GOLD if waiting else MUTED)
        self._update_progress_line()

    # ---------- progress during a run: "3 of 7 . Donna R . Activities" and a thin line along the bar
    def _progress(self):
        if not self.flying:
            return None
        flight = [p for p in self.patients if id(p) in self.flight_ids]
        if not flight:
            return None
        finished = sum(1 for p in flight if p.status in FINISHED_STATES)
        cur = self.current_patient if (self.worker_active and self.current_patient) else None
        return (min(len(flight), finished + (1 if cur else 0)), len(flight), cur.label if cur else "",
                short_step(self.last_step) if cur else "", finished)

    def _progress_text(self):
        if self.cosign_running:
            return self.cosign_progress
        pr = self._progress()
        if not pr:
            return ""
        k, total, label, step, _ = pr
        return " \u00B7 ".join(x for x in (f"{k} of {total}", label, step) if x)

    def _update_progress_line(self):
        pr = self._progress()
        try:
            m = re.search(r"(\d+) of (\d+)", self.cosign_progress) if self.cosign_running else None
            if m and int(m.group(2)):
                self.progress_fill.place(in_=self.bar, relx=0, rely=1.0, anchor="sw",
                                         relwidth=max(0.03, (int(m.group(1)) - 1) / int(m.group(2))), height=3)
            elif pr:
                frac = max(0.03, pr[4] / pr[1])
                self.progress_fill.place(in_=self.bar, relx=0, rely=1.0, anchor="sw", relwidth=frac, height=3)
            else:
                self.progress_fill.place_forget()
        except Exception:
            pass

    def _trail_text(self):
        t = [short_step(x) for x in self.step_trail]
        if not t:
            return "Starting\u2026"
        done = t[:-1][-3:]
        return "  ".join("\u2713 " + x for x in done) + ("  " if done else "") + "\u25B6 " + t[-1]

    # ---------- the status pill and the hazard icon
    def _pill_state(self):
        if self.paused:
            return "\u25CF Paused", GOLD
        if self.worker_active:
            return "\u25CF Running", SKY
        st = self.light_state
        keys = ("raintree", "reader", "reword")
        if any(st.get(k) is None for k in keys):
            return "\u25CF Checking\u2026", MUTED
        bad = [k for k in keys if st.get(k) is False]
        if not bad:
            return "\u25CF Ready", TEAL
        names = {"raintree": "Raintree closed", "reader": "Reader off", "reword": "Rewording off"}
        return "\u25CF " + names[bad[0]] + (f" +{len(bad) - 1}" if len(bad) > 1 else ""), PEACH

    def _refresh_pill(self):
        text, color = self._pill_state()
        try:
            if self.pill.cget("text") != text:
                self.pill.configure(text=text, fg=color)
        except Exception:
            pass

    def _show_status(self):
        lines = [f"Raintree Autopilot, update {APP_VERSION}", ""]
        for k in ("raintree", "reader", "reword"):
            ok = self.light_state.get(k)
            lines.append(f"{'OK  ' if ok else ('OFF ' if ok is False else '... ')} {self.LIGHT_NAMES[k]}: {self.light_why.get(k) or ('not checked yet' if ok is None else '')}")
        lines += ["", "For everything at once, press 'Run full diagnostic' (no patient information in it)."]
        self._text_dialog("Status", "\n".join(lines), extra=[("Run full diagnostic", self._run_diagnostic)], save_name="status_report")

    def _attention_items(self):
        return [(i, p) for i, p in enumerate(self.patients) if p.status in ATTENTION_STATES]

    def _update_hazard(self):
        n = len(self._attention_items())
        try:
            self.hazard_lbl.configure(text=f"\u26A0 {n}" if n else "")
        except Exception:
            pass

    def _show_attention(self):
        items = self._attention_items()
        if not items:
            self._cue_say("Nothing needs your attention.", TEAL)
            return
        d = tk.Toplevel(self, bg=NIGHT)
        d.title("Needs attention")
        d.attributes("-topmost", True)
        for i, p in items:
            fr = tk.Frame(d, bg=PANEL)
            fr.pack(fill="x", padx=10, pady=4)
            word = RESULT_STATES.get(p.status, p.status)
            tk.Label(fr, text=f"\u26A0 {p.label} \u2013 {word}", font=FONT_BOLD, bg=PANEL, fg=GOLD, anchor="w").pack(fill="x", padx=8, pady=(6, 0))
            tk.Label(fr, text=plain_reason(p.reason) or "(no reason given)", font=FONT_SMALL, bg=PANEL, fg=INK, anchor="w",
                     justify="left", wraplength=440).pack(fill="x", padx=8)
            row = tk.Frame(fr, bg=PANEL)
            row.pack(fill="x", padx=8, pady=(2, 6))
            ttk.Button(row, text="Requeue", command=lambda pp=p: (d.destroy(), self._attention_requeue(pp))).pack(side="left")
            ttk.Button(row, text="Copy details", command=lambda pp=p: self._cue_say(self._copy_text(
                f"{pp.label}\t{RESULT_STATES.get(pp.status, pp.status)}\t{pp.reason}", "attention"), TEAL)).pack(side="left", padx=6)
        foot = tk.Frame(d, bg=NIGHT)
        foot.pack(fill="x", padx=10, pady=8)
        ttk.Button(foot, text="Requeue all skipped", command=lambda: (d.destroy(), self._requeue_skipped())).pack(side="left")
        ttk.Button(foot, text="Close", command=d.destroy).pack(side="right")

    def _attention_requeue(self, p):
        if p in self.patients:
            self._requeue_click(self.patients.index(p))
        if self._attention_items():
            self._show_attention()

    # ---------- your own settings: rewording strength, remembered layout, snap to top
    def _set_strength(self, choice):
        strength = "light" if choice == 1 else "standard"
        try:
            write_local({"reword": {"strength": strength}})
            self._cue_say(f"Rewording set to {strength.title()} (saved in your own settings).", TEAL)
        except Exception as ex:
            self._cue_say(f"Couldn't save that setting ({ex}).", PEACH)

    def _set_scaling(self, i):
        value = self.SCALES[i] if 0 <= i < len(self.SCALES) else "auto"
        try:
            write_local({"settings": {"display_scaling": value if value == "auto" else int(value)}})
            self._cue_say("Scaling set to " + ("Auto (measured on Raintree's screen)" if value == "auto" else value + "%")
                          + ". Saved in your own settings.", TEAL)
        except Exception as ex:
            self._cue_say(f"Couldn't save that setting ({ex}).", PEACH)

    def _save_ui(self, **changes):
        try:
            write_local({"ui": changes})
        except Exception:
            pass

    def _restore_ui(self):
        ui = read_local().get("ui", {})
        x, y = ui.get("x"), ui.get("y")
        if isinstance(x, int) and isinstance(y, int):
            sw, sh = self.winfo_screenwidth(), self.winfo_screenheight()
            self.geometry(f"+{min(max(-50, x), sw - 200)}+{min(max(0, y), sh - 60)}")   # always somewhere you can see it
        if ui.get("finished_open"):
            self.finished_open = True
            self._render()
        if ui.get("expanded") and not self.expanded:
            self._toggle_expand()
        if ui.get("log_open") and not self.details_open:
            self._toggle_details()

    def _drag_end(self, e=None):
        if self._drag:
            self._drag = None
            self._save_ui(x=self.winfo_x(), y=self.winfo_y())

    def _snap_top(self):
        """Double-click the grip: move to the top centre of the screen."""
        self.update_idletasks()
        x = max(0, (self.winfo_screenwidth() - self.winfo_width()) // 2)
        self.geometry(f"+{x}+0")
        self._save_ui(x=x, y=0)

    def _migrate_local(self):
        """First start with this update: create settings.local.json, keeping the Raintree program if one was learned."""
        if LOCAL_FILE.exists():
            return
        try:
            proc = json.loads(RECIPE.read_text(encoding="utf-8")).get("window", {}).get("process", "")
            write_local({"window": {"process": proc}} if proc else {})
        except Exception:
            pass

    # ---------- today's history (kept across restarts) and the daily summary
    def _history_file(self, day=None):
        return HISTORY_DIR / f"{day or time.strftime('%Y-%m-%d')}.json"

    def _save_history(self):
        try:
            HISTORY_DIR.mkdir(exist_ok=True)
            self._history_file().write_text(json.dumps(self.results), encoding="utf-8")
            for f in HISTORY_DIR.glob("*.json"):
                if time.time() - f.stat().st_mtime > 14 * 86400:
                    f.unlink()
        except Exception:
            pass

    def _load_history(self):
        try:
            rows = json.loads(self._history_file().read_text(encoding="utf-8"))
        except Exception:
            return
        self.results = [tuple(r) for r in rows if isinstance(r, (list, tuple)) and len(r) == 4]
        for when, label, word, why in self.results:
            self.res_tree.insert("", "end", values=(when, label, word, self._wrap(why or "", 60)), tags=(word,))
        self._refresh_results_label()
        waiting = sum(1 for p in self.patients if p.status == "waiting")
        if self.results:
            self._cue_say(f"Restored {len(self.results)} result(s) from earlier today"
                          + (f"; {waiting} patient(s) still waiting, press Start to carry on." if waiting else "."), TEAL)

    def _daily_summary(self):
        c = self._results_counts()
        lines = [f"Today, {time.strftime('%a %d %b %Y')}: " + (", ".join(f"{c[w]} {w}" for w in RESULT_ORDER if c.get(w)) or "nothing has run yet"), ""]
        look = [(w, l, r, y) for w, l, r, y in self.results if r in ("Check", "Not signed", "Skipped", "Not found", "Not run")]
        if look:
            lines.append("Needs a look:")
            lines += [f"  {w}  {l}  {r}: {plain_reason(y) or '(no reason given)'}" for w, l, r, y in look]
            lines.append("")
        lines.append("Everything today:")
        lines += [f"  {w}  {l}  {r}" for w, l, r, y in self.results]
        self._text_dialog("Today's summary", "\n".join(lines), save_name="daily_summary")

    def _render(self):
        self._update_badge()
        self._update_requeue_btn()
        self._update_hazard()
        for w in self.rows.winfo_children():
            w.destroy()
        if not self.patients:
            tk.Label(self.rows, text="Queue empty. Type a checked-in patient above and click the green \u2713.",
                     font=FONT_SMALL, bg=PANEL, fg=MUTED, anchor="w", padx=12, pady=12).pack(fill="x")
            return
        active = [(i, p) for i, p in enumerate(self.patients) if p.status not in FINISHED_STATES]
        finished = [(i, p) for i, p in enumerate(self.patients) if p.status in FINISHED_STATES]
        for idx, p in active:
            self._draw_row(idx, p)
        if finished:
            self._draw_finished_header(finished)
            if self.finished_open:
                for idx, p in finished:
                    self._draw_row(idx, p)

    def _draw_finished_header(self, finished):
        """'Finished (3): 2 Done, 1 Check': click to show or hide the patients that have already run."""
        counts = {}
        for _, p in finished:
            word = RESULT_STATES.get(p.status, p.status)
            counts[word] = counts.get(word, 0) + 1
        summary = ", ".join(f"{n} {w}" for w, n in counts.items())
        head = tk.Label(self.rows, text=f"{chr(0x25BE) if self.finished_open else chr(0x25B8)} Finished ({len(finished)}): {summary}",
                        font=FONT_SMALL, bg=NIGHT, fg=GOLD if counts.get("Check") or counts.get("Skipped") else MUTED,
                        anchor="w", padx=12, pady=6, cursor="hand2")
        head.pack(fill="x")
        head.bind("<Button-1>", lambda e: self._toggle_finished())
        tk.Frame(self.rows, bg=LINE, height=1).pack(fill="x")

    def _toggle_finished(self):
        self.finished_open = not self.finished_open
        self._render()
        self._save_ui(finished_open=self.finished_open)

    def _draw_row(self, idx, p):
        """One patient's row in the queue."""
        bg = PANEL_HI if idx == self.selected else PANEL
        text, color = STATUS.get(p.status, ("", MUTED))
        row = tk.Frame(self.rows, bg=bg)
        row.pack(fill="x")
        tk.Frame(row, bg=color, width=4).pack(side="left", fill="y")
        mid = tk.Frame(row, bg=bg)
        mid.pack(side="left", fill="x", expand=True, padx=(10, 8), pady=5)
        top = tk.Frame(mid, bg=bg)
        top.pack(fill="x")
        tk.Label(top, text=f"{idx + 1}.", font=FONT_SMALL, bg=bg, fg=MUTED, width=3, anchor="w").pack(side="left")
        tk.Label(top, text=p.label, font=("Segoe UI", 11, "bold"), bg=bg, fg=INK, anchor="w").pack(side="left")
        tk.Label(top, text=text, font=FONT_SMALL, bg=bg, fg=color, anchor="e").pack(side="right")
        rq = None
        if p.status in REQUEUE_STATES or p.status == "check":
            rq = tk.Label(top, text="\u21BB Requeue", font=FONT_SMALL, bg=bg, fg=SKY, cursor="hand2", padx=6)
            rq.pack(side="right")
            rq.bind("<Button-1>", lambda e, i=idx: self._requeue_click(i))
        wf = tk.Label(top, text="Note + charges" if p.workflow == 2 else "Note", font=FONT_SMALL, bg=DEEP,
                      fg=GOLD if p.workflow == 2 else MUTED, padx=7, cursor="hand2" if p.status == "waiting" else "")
        wf.pack(side="right", padx=(0, 8))
        if p.status == "waiting":   # click the badge to switch between the two workflows
            wf.bind("<Button-1>", lambda e, i=idx: self._flip_workflow(i))
        widgets = [w for w in [row, mid, top] + list(top.winfo_children()) if w is not rq and w is not wf]   # links keep their own click
        if p.status == "running":
            self._trail_lbl = tk.Label(mid, text=self._trail_text(), font=FONT_SMALL, bg=bg, fg=SKY, anchor="w", justify="left", wraplength=440)
            self._trail_lbl.pack(fill="x", padx=(24, 0))
        if p.status in ("waiting", "running"):
            self._build_skip_row(mid, bg, idx, p)
        if p.reason:
            r = tk.Label(mid, text=plain_reason(p.reason), font=FONT_SMALL, bg=bg, fg=MUTED, anchor="w",
                         justify="left", wraplength=420)
            r.pack(fill="x", padx=(24, 0))
            widgets.append(r)
        tk.Frame(self.rows, bg=LINE, height=1).pack(fill="x")
        for w in widgets:
            w.bind("<Button-1>", lambda e, i=idx: self._select(i))
            w.bind("<Button-3>", lambda e, i=idx: self._row_menu(e, i))

    # ---------- per-patient skip list (Skip checkbox; when ticked, a multi-select dropdown of items to leave alone)
    def _skip_options(self):
        settings, _ = self._recipe_settings()
        opts = settings.get("skip_options") or DEFAULT_SKIP_OPTIONS
        return [{"id": str(o["id"]).upper(), "label": o.get("label", o["id"])} for o in opts if o.get("id")]

    @staticmethod
    def _skip_text(p):
        return ("Skip: " + ", ".join(p.skip) if p.skip else "+ Skip") + " \u25BE"

    def _build_skip_row(self, mid, bg, idx, p):
        """A small chip: '+ Skip' or 'Skip: MT'. Click it to tick the items to leave alone for this patient."""
        line = tk.Frame(mid, bg=bg)
        line.pack(fill="x", padx=(24, 0), pady=(2, 0))
        locked = p.status == "running"
        mb = tk.Menubutton(line, text=self._skip_text(p), font=FONT_SMALL, bg=PANEL_HI if p.skip else DEEP,
                           fg=GOLD if p.skip else MUTED, activebackground=PANEL, activeforeground=GOLD, relief="flat", bd=0,
                           padx=8, pady=1, state="disabled" if locked else "normal", direction="below", cursor="hand2")
        menu = tk.Menu(mb, tearoff=0, font=FONT_SMALL, bg=PANEL, fg=INK, activebackground=PANEL_HI,
                       activeforeground=GOLD, selectcolor=GOLD, bd=0, relief="flat")
        menu._vars = []  # keep the checkbox variables alive
        for o in self._skip_options():
            v = tk.BooleanVar(value=o["id"] in p.skip)
            menu._vars.append(v)
            menu.add_checkbutton(label=o["label"], variable=v,
                                 command=lambda oid=o["id"], v=v: self._toggle_skip(idx, oid, v.get(), mb))
        menu.add_separator()
        menu.add_command(label="Don't skip anything", command=lambda: self._set_skip_on(idx, False))
        mb.configure(menu=menu)
        mb.pack(side="left")

    def _set_skip_on(self, idx, on):
        if 0 <= idx < len(self.patients):
            p = self.patients[idx]
            p.skip_on = bool(on)
            if not on:
                p.skip = []  # unticking clears the list, so nothing is skipped by accident
            self._save_queue()
            self._render()

    def _toggle_skip(self, idx, oid, on, button=None):
        if 0 <= idx < len(self.patients):
            p = self.patients[idx]
            ids = [i for i in p.skip if i != oid] + ([oid] if on else [])
            order = [o["id"] for o in self._skip_options()]
            p.skip = sorted(set(ids), key=lambda i: order.index(i) if i in order else 99)
            p.skip_on = bool(p.skip)   # the chip: picking an item turns skipping on, clearing them all turns it off
            self._save_queue()
            if button is not None:
                button.configure(text=self._skip_text(p))

    def _flip_workflow(self, idx):
        if 0 <= idx < len(self.patients):
            self._set_workflow(idx, 0 if self.patients[idx].workflow == 2 else 1)
            self._render()

    def _set_workflow(self, idx, choice):
        if 0 <= idx < len(self.patients):
            self.patients[idx].workflow = 2 if choice == 1 else 1
            self._save_queue()

    def _select(self, idx):
        self.selected = None if self.selected == idx else idx
        self._render()

    def _row_menu(self, event, idx):
        self.selected = idx
        self._render()
        menu = tk.Menu(self, tearoff=0, font=FONT, bg=PANEL, fg=INK, activebackground=PANEL_HI,
                       activeforeground=GOLD, bd=0, relief="flat")
        p = self.patients[idx]
        if p.status in FINISHED_STATES:
            menu.add_command(label=f"Requeue {p.label} (same name)", command=lambda: self._requeue_click(idx, use_suggestion=False))
            sug = suggest_entry(p.reason)
            if sug:
                menu.add_command(label=f"Requeue as {sug}", command=lambda: self._requeue_click(idx, use_suggestion=True))
        if self.patients[idx].status != "running":
            menu.add_command(label=f"Delete {self.patients[idx].label}", command=self._remove)
        if any(p.status in ("done", "check", "found") for p in self.patients):
            menu.add_command(label="Clear finished", command=self._clear_finished)
        try:
            menu.tk_popup(event.x_root, event.y_root)
        finally:
            menu.grab_release()

    def _delete_key(self, event):
        if event.widget is not self.entry and self.selected is not None:
            if self.patients[self.selected].status != "running":
                self._remove()

    def _requeue(self, idx, use_suggestion=True):
        """Put a finished patient back in the queue, keeping the workflow and Skip choices. If the reason says how to fix the
        name ('Add more letters, for example Donna Rev'), that longer name is used. Returns 'ok', 'duplicate' or 'busy'."""
        if not (0 <= idx < len(self.patients)):
            return "busy"
        p = self.patients[idx]
        if p.status == "running":
            return "busy"
        first, initial = p.first, p.initial
        sug = suggest_entry(p.reason) if use_suggestion else None
        if sug:
            good, _ = parse_queue(sug)
            if good:
                first, initial = good[0][0], good[0][1]
        if any(q is not p and q.status in ("waiting", "running") and (q.first.lower(), q.initial.lower()) == (first.lower(), initial.lower())
               for q in self.patients):
            return "duplicate"   # the same patient is already waiting
        p.first, p.initial = first, initial
        p.status, p.reason = "waiting", ""
        if self.flying:
            self.flight_ids.add(id(p))
        self.patients.append(self.patients.pop(idx))   # to the end: it runs after the ones already waiting
        self.selected = None
        self._save_queue()
        self._render()
        if self.flying and not self.worker_active:
            self._launch_next()
        return "ok"

    def _requeue_click(self, idx, use_suggestion=True):
        label = self.patients[idx].label if 0 <= idx < len(self.patients) else ""
        r = self._requeue(idx, use_suggestion)
        self._cue_say({"ok": f"Requeued {label}. Press Start when you are ready.",
                       "duplicate": f"{label} is already waiting in the queue.",
                       "busy": "That patient is running right now."}[r], TEAL if r == "ok" else GOLD)

    def _requeue_skipped(self):
        """Put back everyone who was skipped, not found or not run (patients that finished fine are left alone)."""
        todo = [p for p in self.patients if p.status in REQUEUE_STATES]
        if not todo:
            self._cue_say("Nobody was skipped, so there is nothing to requeue.", GOLD)
            return
        ok = dup = longer = 0
        for p in todo:
            before = (p.first, p.initial)
            r = self._requeue(self.patients.index(p))
            if r == "ok":
                ok += 1
                longer += (p.first, p.initial) != before
            elif r == "duplicate":
                dup += 1
        msg = f"Requeued {ok} patient(s)"
        msg += f" ({longer} with a longer name so they can't be mixed up)" if longer else ""
        msg += f"; {dup} already waiting" if dup else ""
        self._cue_say(msg + ". Press Start when you are ready.", TEAL if ok else GOLD)

    def _update_requeue_btn(self):
        n = sum(1 for p in self.patients if p.status in REQUEUE_STATES)
        try:
            self.requeue_btn.configure(text=f"Requeue skipped ({n})" if n else "Requeue skipped", state="normal" if n else "disabled")
        except Exception:
            pass

    def _remove(self):
        if self.selected is not None and self.patients[self.selected].status != "running":
            self.patients.pop(self.selected)
            self.selected = None
            self._save_queue()
            self._render()

    def _clear_finished(self):
        self.patients = [p for p in self.patients if p.status not in ("done", "check", "found")]
        self.selected = None
        self._save_queue()
        self._render()

    def _add(self):
        if getattr(self, "_has_ph", False):
            return
        raw = self.entry.get().strip()
        if not raw:
            return
        good, bad = parse_queue(raw)
        if bad:
            self.hint_lbl.configure(text=f"Use First + Last initial (e.g. Donna R). Check: {', '.join(bad)}", fg=PEACH)
        else:
            self.hint_lbl.configure(text="Added to queue.", fg=TEAL)
        default_wf = self.quick_wf.get()
        have = {(p.first.lower(), p.initial.lower()) for p in self.patients if p.status in ("waiting", "running")}
        added = 0
        for f, i, wf, sk in good:
            final_wf = wf if re.search(r"\(\s*[12]\s*\)", raw) else default_wf
            if (f.lower(), i.lower()) not in have:
                self.patients.append(Patient(f, i, workflow=final_wf, skip=sk))
                added += 1
        if added:
            self.entry.delete(0, "end")
            self._save_queue()
            self._render()
            # If already flying and idling, immediately pick up the new patient!
            if self.flying and not self.worker_active:
                self._launch_next()

    # ---------- continuous flight loop
    def _skip_problems(self):
        """Waiting patients with Skip ticked but no item chosen: almost certainly a slip, and it would
        bill something that was meant to be left out."""
        return [p.label for p in self.patients if p.status == "waiting" and p.skip_on and not p.skip]

    def _start_flight(self):
        if self.flying:
            return
        if self.cosign_on:
            self._start_cosign()
            return
        self.flight_ids = {id(p) for p in self.patients if p.status == "waiting"}
        bad = self._skip_problems()
        if bad:
            self.hint_lbl.configure(text=f"Skip is ticked for {', '.join(bad)} but no items are chosen. "
                                         "Pick an item, or untick Skip.", fg=PEACH)
            self.now_lbl.configure(text="Not started: finish the Skip choices first.")
            self.tabs.select(self.queue_tab)
            return
        self.flying = True
        self.fly_btn.configure(state="disabled", bg=PANEL, fg=MUTED)
        self.stop_btn.configure(state="normal", bg=RED, fg=INK)
        self.mode_box.configure(state="disabled")
        try:
            STOP_FILE.unlink()
        except FileNotFoundError:
            pass
        self._write_log("=== Flight started (continuous queue mode) ===")
        self._update_badge()
        self._launch_next()

    def _stop_flight(self):
        self.flying = False
        STOP_FILE.write_text("stop", encoding="utf-8")
        self.stop_btn.configure(state="disabled", bg=PANEL, fg=RED)
        self.now_lbl.configure(text="Stopping after current action...")
        self._write_log("=== Stop requested ===")
        self._log_event("app", "Stop pressed", "Stop pressed" + (" during Co-Sign" if self.cosign_running else ""))
        if not self.worker_active:
            self._on_flight_stopped()
            if self.cosign_on:
                self.now_lbl.configure(text="Stopped. Co-Sign is still chosen: press \u2708 to start it again.")
        else:
            self.after(6000 if self.cosign_running else 20000, self._force_stop)

    def _force_stop(self):
        if self.proc and self.proc.poll() is None:
            self.proc.kill()

    def _on_flight_stopped(self):
        self.flying = False
        self.worker_active = False
        self.current_patient = None
        self.paused = False
        self.resume_btn.pack_forget()
        for f in (STOP_FILE, PAUSE_FILE):
            try:
                f.unlink()
            except FileNotFoundError:
                pass
        self.fly_btn.configure(state="normal", bg=SKY, fg=DEEP)
        self.stop_btn.configure(state="disabled", bg=PANEL, fg=RED)
        self.mode_box.configure(state="readonly")
        self.now_lbl.configure(text="Stopped. Review and sign completed notes in Raintree.")
        self._render()
        self._sync_capture()
        if self.hide_while_working.get():
            self._pop_up()
        self._show_waiting_errors()

    # ---------- Co-Sign: one batch sign-off of the notes ticked in Raintree
    def _start_cosign(self, auto=False):
        """auto: the window restarting Co-Sign after it froze (your 1-minute rule, update 64). It takes over from
        whatever Raintree shows and never asks the start question again."""
        if not auto:
            self._cosign_restarts = 0
        self._cosign_auto = auto
        self.silent_flagged = False
        self.flying = True
        self.cosign_running = True
        self.cosign_progress = "Co-Sign: starting"
        self.flight_ids = set()
        self.fly_btn.configure(state="disabled", bg=PANEL, fg=MUTED)
        self.stop_btn.configure(state="normal", bg=RED, fg=INK)
        self.mode_box.configure(state="disabled")
        for f in (STOP_FILE, PAUSE_FILE):
            try:
                f.unlink()
            except FileNotFoundError:
                pass
        self._write_log("=== Co-Sign started ===" if not auto else
                        f"=== Co-Sign restarted (it froze; restart {self._cosign_restarts} of 5) ===")
        keep = list(self.detail_buf) if auto else []
        self.detail_buf, self.detail_who, self._cosign_clean, self._cosign_masked = keep, None, False, ""
        self._hang_mark = self._hang_size()  # (detail_who stays None:
        # the co-sign record is handled once, when the batch ends)
        self.now_lbl.configure(text="Co-Sign: reading the ticked notes in Raintree. Please don't touch the mouse or keyboard.")
        self.worker_active = True
        self.current_patient = None
        self.step_trail = []
        self._update_badge()
        cmd = [python_for_worker(), str(HERE / "autopilot.py"), "cosign", "--recipe", str(RECIPE),
               "--mode", self.mode.get(), "--ui-pipe", "--stop-file", str(STOP_FILE), "--pause-file", str(PAUSE_FILE)]
        if auto:
            cmd.append("--no-confirm")
        env = dict(os.environ, PYTHONIOENCODING="utf-8", PYTHONUNBUFFERED="1")
        try:
            self.proc = subprocess.Popen(cmd, cwd=str(HERE), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                         stderr=subprocess.STDOUT, text=True, encoding="utf-8", errors="replace", env=env,
                                         creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        except Exception as e:
            self._write_log(f"Co-Sign couldn't start: {e}")
            self.worker_active = False
            self._end_cosign(f"Co-Sign couldn't start: {e}")
            return
        if self.hide_while_working.get():
            self.attributes("-topmost", False)
            self.iconify()
        threading.Thread(target=self._read_worker, daemon=True).start()

    def _cosign_finished(self, data):
        summary = data.get("summary", "")
        self._cosign_clean = not (data.get("notsigned") or data.get("check") or data.get("stopped"))
        self._cosign_masked = data.get("summary_masked") or ""
        self._write_log(summary)
        self.cosign_summary = summary

    def _end_cosign(self, text=None):
        """The batch is over. Co-Sign stays chosen and the bar is reset first, so the plane can start it again."""
        froze = not self.cosign_summary and self.flying and getattr(self, "_cosign_restarts", 0) < 5 and not text
        if froze:
            # your rule (update 64): Co-Sign froze or went silent for a minute and was ended; start it again, it
            # takes over from wherever Raintree is
            self._cosign_restarts = getattr(self, "_cosign_restarts", 0) + 1
            self.detail_buf.append(f"{time.strftime('%H:%M:%S')}  co-sign: no response for a minute: ended and "
                                   f"restarted it ({self._cosign_restarts} of 5)")
            self._write_log(f"Co-Sign didn't respond for a minute: restarting it ({self._cosign_restarts} of 5).")
            self.cosign_running = False
            self.worker_active = False
            self.proc = None
            self.after(1500, lambda: self._start_cosign(auto=True))
            return
        self.cosign_running = False
        self.cosign_progress = ""
        summary = self.cosign_summary
        try:
            self._on_flight_stopped()       # update 56: the bar is ready again before anything else happens
        except Exception as e:
            self._window_problem(e, "ending Co-Sign")
        self.cosign_on = True
        # the step-by-step record: cleared if every note signed cleanly, otherwise shown and saved
        masked_summary = getattr(self, "_cosign_masked", "") or summary
        first_line = (masked_summary.splitlines() or [text or "ended without a report"])[0]
        if getattr(self, "_cosign_clean", False):
            self.detail_buf, self.detail_who = [], None
            self._log_event("cosign", "Clean", first_line)
        else:
            self._log_event("cosign", "Problems" if masked_summary else "Ended early", first_line,
                            lines=list(self.detail_buf) + ([""] + masked_summary.splitlines()[1:] if masked_summary else []))
            lines, self.detail_buf, self.detail_who = self.detail_buf, [], None
            first = (summary.splitlines() or [text or "ended without a report"])[0]
            head = "---- Details: Co-Sign batch ----"
            block = [head, f"Result: {first}"] + (lines or ["(no record: Co-Sign never got to read the screen)"])
            block.append("-" * len(head))
            self._write_log("\n".join(block))
            self._save_failed(block)
        self.cosign_summary = ""
        self._on_flight_stopped()
        self.cosign_on = True   # update 53: Co-Sign stays chosen, so the plane starts it again straight away
        first = (summary.splitlines() or [text or "Co-Sign ended without a report: open the log (Show log) to see why."])[0]
        self.now_lbl.configure(text=first + "  Co-Sign is still chosen: press \u2708 to start it again "
                                            "(or pick 1: Note for the queue).")
        self._pop_up()
        if summary:
            self._text_dialog("Co-Sign report", summary, save_name="cosign_report")
            self.tabs.select(self.results_tab)

    def _launch_next(self):
        if not self.flying or self.worker_active:
            return
        nxt = next((p for p in self.patients if p.status == "waiting"), None)
        if nxt is not None:
            self._hang_mark = self._hang_size()
        if nxt is None:
            self.now_lbl.configure(text="In flight — waiting for next checked-in patient (click green \u2713 to add, red \u25A0 to stop).")
            self._update_badge()
            if self.hide_while_working.get():
                self._pop_up()
            self._show_waiting_errors()
            return
        if self.expanded:  # the big panel would cover half of Raintree: just the bar while a patient runs
            self._toggle_expand()
            self._reexpand = True
        self.worker_active = True
        self.current_patient = nxt
        nxt.status = "running"
        nxt.reason = ""
        self._render()
        self.now_lbl.configure(text=f"Working on {nxt.label}...")
        if self.hide_while_working.get():
            self.attributes("-topmost", False)
            self.iconify()
            self.after(400, lambda: self._spawn_single(nxt))
        else:
            self._spawn_single(nxt)

    def _spawn_single(self, pt):
        if not self.flying:
            pt.status = "waiting"
            self._on_flight_stopped()
            return
        arg = pt.queue_line()  # e.g. "Donna R (2) [skip MT]"
        cmd = [python_for_worker(), str(HERE / "autopilot.py"), "batch",
               "--recipe", str(RECIPE), "--patients", arg,
               "--mode", self.mode.get(), "--ui-pipe", "--stop-file", str(STOP_FILE), "--pause-file", str(PAUSE_FILE)]
        env = dict(os.environ, PYTHONIOENCODING="utf-8", PYTHONUNBUFFERED="1")
        try:
            self.proc = subprocess.Popen(cmd, cwd=str(HERE), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                         stderr=subprocess.STDOUT, text=True, encoding="utf-8", errors="replace", env=env,
                                         creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        except Exception as e:
            pt.status = "skipped"
            pt.reason = f"Launch failed: {e}"
            self.worker_active = False
            self._on_flight_stopped()
            return
        threading.Thread(target=self._read_worker, daemon=True).start()

    def _read_worker(self):
        """Pass the worker's messages to the window. Whatever happens while reading, the window is always told
        when the worker has ended (update 53: before, one unreadable character stopped this reader, the window
        never heard that the run was over, and the plane stayed greyed out)."""
        proc = self.proc
        try:
            for line in proc.stdout:
                line = line.rstrip("\n")
                try:
                    msg = json.loads(line)
                except ValueError:
                    self.msgs.put(("log", line))
                    continue
                if isinstance(msg, dict):
                    self.msgs.put((msg.get("t"), msg))
                else:
                    self.msgs.put(("log", line))
        except Exception as e:
            self.msgs.put(("log", f"(stopped reading Autopilot's messages: {type(e).__name__})"))
        finally:
            try:
                rc = proc.wait()
            except Exception:
                rc = None
            self.msgs.put(("worker_exit", rc))

    def _pop_up(self):
        self.deiconify()
        self.lift()
        self.attributes("-topmost", True)

    def _send(self, obj):
        try:
            self.proc.stdin.write(json.dumps(obj) + "\n")
            self.proc.stdin.flush()
        except Exception:
            pass

    def _ask(self, prompt):
        self.asking = True
        self._pop_up()
        d = tk.Toplevel(self, bg=NIGHT)
        self._ask_dialog = d
        d.title("Autopilot needs you")
        d.transient(self)
        d.attributes("-topmost", True)
        d.resizable(False, False)
        self.after(30, lambda: self._dark_title_bar(d))
        frame = ttk.Frame(d, padding=14)
        frame.pack(fill="both", expand=True)
        ttk.Label(frame, text=prompt.strip(), wraplength=360, justify="left").pack(anchor="w")
        entry = None
        low = prompt.lower()
        if "y = co-sign" in low:
            choices = [("Co-sign them", "y"), ("Cancel", "q")]
        elif "s = skip" in low and "co-sign" in low:
            choices = [("Sign this one", ""), ("Skip", "s"), ("Stop", "q")]
        elif "s = skip" in low:
            choices = [("Do it", ""), ("Skip", "s"), ("Stop", "q")]
        elif "n = next" in low:
            choices = [("Open this one", ""), ("Next", "n"), ("Stop", "q")]
        else:
            entry = ttk.Entry(frame)
            entry.pack(fill="x", pady=(8, 0))
            choices = [("OK", None), ("Stop", "q")]
        btns = ttk.Frame(frame)
        btns.pack(fill="x", pady=(12, 0))

        def reply(val):
            self.asking = False
            self.last_msg_t = time.time()
            d.destroy()
            ans = entry.get().strip() if val is None else val
            if ans == "q":
                self._stop_flight()
            if self.hide_while_working.get():
                self.attributes("-topmost", False)
                self.iconify()
            self.after(400, lambda: self._send({"answer": ans}))

        for i, (lab, val) in enumerate(choices):
            ttk.Button(btns, text=lab, command=lambda v=val: reply(v)).pack(side="left", padx=(0, 6))
        d.bind("<Return>", lambda e: reply(choices[0][1]))
        d.protocol("WM_DELETE_WINDOW", lambda: reply("q"))
        (entry or d).focus_set()
        self.bell()

    # ---------- status lights loop
    def _status_loop(self):
        reader, reader_at = None, 0.0
        while True:
            if not self.worker_active:
                states, why = {}, {}
                try:
                    title_re = load_merged_recipe()["window"].get("title_re", "raintree")
                except Exception:
                    title_re = "raintree"
                if health is not None:
                    states["raintree"], why["raintree"] = health.check_raintree(window_titles(), title_re)
                    # the text reader is tested once while it works, and retried every 30 seconds while it doesn't
                    if reader is None or (not reader[0] and time.time() - reader_at > 30):
                        reader = health.check_reader(python_for_worker(), str(HERE / "autopilot.py"), str(HERE), recipe_path=str(RECIPE))
                        reader_at = time.time()
                    states["reader"], why["reader"] = reader
                    try:
                        cfg = load_merged_recipe().get("reword", {})
                    except Exception:
                        cfg = {}
                    states["reword"], why["reword"] = health.check_reword(cfg)
                else:  # health.py missing: the plain checks, without reasons
                    try:
                        rx = re.compile(title_re, re.I)
                    except re.error:
                        rx = re.compile("raintree", re.I)
                    states["raintree"] = any(rx.search(t) and "autopilot" not in t.lower() for t in window_titles())
                    states["reader"] = bool(reader and reader[0])
                    states["reword"] = False
                self.msgs.put(("lights", states))
                self.msgs.put(("light_why", why))
            time.sleep(5)

    LIGHT_NAMES = {"raintree": "Raintree (RT)", "reader": "Text reader (OCR)", "reword": "Rewording model (AI)"}
    LIGHT_TESTS = {"raintree": "Is a Raintree window open?",
                   "reader": "Can Autopilot read text off the screen? (runs autopilot.py ocr-test)",
                   "reword": "Is Ollama running with the rewording model installed?"}

    def _note_light_why(self, why):
        """Log the reason once whenever a light turns orange or its reason changes."""
        for k, text in why.items():
            if self.light_state.get(k) is False and self.light_why.get(k) != text:
                self._write_log(f"! {self.LIGHT_NAMES[k]} is orange: {text}")
        self.light_why = dict(why)

    def _show_light(self, key):
        ok = self.light_state.get(key)
        why = self.light_why.get(key) or ("Not checked yet. This takes a few seconds after the window opens." if ok is None else "")
        status = "green: working" if ok else ("orange: not working" if ok is False else "not checked yet")
        body = (f"{self.LIGHT_NAMES[key]}  -  {status}\n\nWhat it tests: {self.LIGHT_TESTS[key]}\n\n{why}\n\n"
                "To send this to me: select the text and press Ctrl+C, or press Copy. "
                "For everything at once, press 'Run full diagnostic': it writes a text file (no patient information) and opens it.")
        self._text_dialog(self.LIGHT_NAMES[key], body, extra=[("Run full diagnostic", self._run_diagnostic)], save_name="light_report")

    # ---------- dialogs whose text you can select and copy
    def _copy_text(self, text, name="copied_text"):
        """Put text on the clipboard. If Windows won't allow it, save it to a file next to Autopilot and open that
        instead. Returns a short message to show the person."""
        try:
            self.clipboard_clear()
            self.clipboard_append(text)
            self.update()
            if self.clipboard_get() == text:
                return "Copied to the clipboard."
        except Exception:
            pass
        path = HERE / f"{name}.txt"
        try:
            path.write_text(text, encoding="utf-8")
        except OSError as e:
            return f"Could not copy or save ({e})."
        try:
            os.startfile(str(path))  # Windows: opens it in Notepad
            return f"The clipboard was blocked, so it was saved as {path.name} and opened."
        except Exception:
            return f"The clipboard was blocked, so it was saved as {path}."

    def _text_dialog(self, title, text, extra=(), save_name="report"):
        """A window with text you can highlight and copy (Ctrl+C), plus Copy, Save and Close buttons."""
        d = tk.Toplevel(self, bg=NIGHT)
        d.title(title)
        d.attributes("-topmost", True)
        lines = sum(max(1, len(ln) // 84 + 1) for ln in text.split("\n"))
        box = tk.Text(d, width=88, height=min(26, max(6, lines + 1)), font=("Consolas", 10), bg=DEEP, fg=INK, relief="flat",
                      wrap="word", padx=10, pady=8, insertbackground=INK, selectbackground=PANEL_HI, inactiveselectbackground=PANEL_HI)
        box.insert("1.0", text)

        box.bind("<Key>", lambda e: readonly_key(e.state, e.keysym))
        box.bind("<Control-a>", lambda e: (box.tag_add("sel", "1.0", "end"), "break")[1])
        box.pack(padx=10, pady=(10, 4))
        status = tk.Label(d, text="You can highlight the text and press Ctrl+C.", font=FONT_SMALL, bg=NIGHT, fg=MUTED, anchor="w")
        status.pack(fill="x", padx=12)
        row = tk.Frame(d, bg=NIGHT)
        row.pack(pady=(4, 12))
        ttk.Button(row, text="Copy all", command=lambda: status.configure(text=self._copy_text(text, save_name))).pack(side="left", padx=4)
        ttk.Button(row, text="Save as file", command=lambda: status.configure(text=self._save_text(text, save_name))).pack(side="left", padx=4)
        for label, fn in extra:
            ttk.Button(row, text=label, command=lambda f=fn: f(status)).pack(side="left", padx=4)
        ttk.Button(row, text="Close", command=d.destroy).pack(side="left", padx=4)
        box.focus_set()
        return d

    def _copy_log(self):
        """The run log, with patients' first names masked, ready to paste or send."""
        try:
            raw = self.log.get("1.0", "end").strip()
        except Exception:
            raw = ""
        names = list(self.patients) + ([self.current_patient] if self.current_patient else [])
        text = mask_first_names(raw, names) or "The log is empty."
        self.hint_lbl.configure(text="Log: " + self._copy_text(text, "run_log") + " (first names are masked)", fg=TEAL)

    def _save_text(self, text, name):
        path = HERE / f"{name}.txt"
        try:
            path.write_text(text, encoding="utf-8")
        except OSError as e:
            return f"Could not save ({e})."
        try:
            os.startfile(str(path))
        except Exception:
            pass
        return f"Saved as {path.name} in the Autopilot folder."

    def _run_diagnostic(self, status=None):
        if getattr(self, "diag_running", False):
            return
        self.diag_running = True
        if status is not None:
            status.configure(text="Running the diagnostic. This takes about 20 seconds; a text file opens when it is done.")
        threading.Thread(target=self._diag_thread, daemon=True).start()

    def _diag_thread(self):
        cmd = [python_for_worker(), str(HERE / "autopilot.py"), "diagnose", "--recipe", str(RECIPE)]
        try:
            r = subprocess.run(cmd, cwd=str(HERE), capture_output=True, text=True, encoding="utf-8", timeout=180,
                               creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            text = (r.stdout or "").strip() or ("The diagnostic printed nothing.\n" + (r.stderr or "")[-1500:])
        except Exception as e:
            text = f"The diagnostic could not run: {e}"
        try:
            (HERE / "diagnose_report.txt").write_text(text, encoding="utf-8")
        except OSError:
            pass
        self.msgs.put(("diag_done", text))

    def _diag_done(self, text):
        self.diag_running = False
        try:
            os.startfile(str(HERE / "diagnose_report.txt"))
        except Exception:
            pass
        self._text_dialog("Diagnostic report", text + "\n\n(Also saved as diagnose_report.txt in the Autopilot folder.)", save_name="diagnose_report")

    def _stuck_limits(self):
        try:
            cfg = load_merged_recipe().get("settings", {})
        except Exception:
            cfg = {}
        return cfg.get("stuck_minutes", 1), cfg.get("stuck_grace_minutes", 2)

    def _watch_worker(self):
        """Second line of defence: if the worker has said nothing at all for the stuck limit plus its grace
        period (so it can't even report on itself), note it and end it so the queue can move on."""
        mins, grace = self._stuck_limits()
        if not mins or not self.worker_active or not self.proc or self.asking or self.paused or self.silent_flagged:
            return  # (update 50: time spent paused for the hands-off guard is not "no response")
        if self.cosign_running:
            # your rule (update 64): Co-Sign sends a heartbeat every 5 s; 75 s of silence means it froze
            if time.time() - self.last_msg_t > 75:
                self.silent_flagged = True
                self._log_event("stuck", "Stuck", "Co-Sign gave no sign of life for 75 seconds: ended and restarted")
                self._force_stop()
            return
        if time.time() - self.last_msg_t > (mins + grace + 2) * 60:
            self.silent_flagged = True
            who = self.current_patient.label if self.current_patient else ""
            where = (' during "%s"' % self.last_step) if self.last_step else ""
            msg = "No response from Autopilot for %d minutes%s. It was ended so the next patient can run." % (
                int(mins + grace + 2), where)
            self._add_error(who, msg)
            if self.current_patient:
                self.current_patient.status = "skipped"
                self.current_patient.reason = "Stuck: no response"
                self._render()
            self._force_stop()

    def _pump(self):
        """Handle Autopilot's messages every 0.1 s. Update 56: whatever goes wrong while handling one, the next
        round is always scheduled (before, one error here stopped the window listening for good, so a run that
        ended was never noticed and Co-Sign couldn't be started again), and an error while a run was ending still
        resets the bar."""
        self._pump_kind = None
        try:
            self._pump_body()
        except Exception as e:
            self._window_problem(e, self._pump_kind)
        for step in (self._sync_banner, self._sync_capture, self._check_orphan, self._check_pause_minute):
            try:
                step()
            except Exception as e:
                self._window_problem(e, step.__name__)
        self.after(100, self._pump)

    def _window_problem(self, e, during):
        import traceback
        where = [f"{fr.name} line {fr.lineno}" for fr in traceback.extract_tb(e.__traceback__)[-6:]]
        key = (type(e).__name__, tuple(where[-2:]))
        if key != getattr(self, "_last_window_problem", None):   # the same problem every 0.1 s is reported once
            self._last_window_problem = key
            try:
                self._write_log(f"(The Autopilot window hit a problem: {type(e).__name__}: {e}. It carried on.)")
                self._log_event("app", "Window error", f"{type(e).__name__}: {e} (while handling: {during or '?'})",
                                lines=["Where (Autopilot's own code): " + " <- ".join(reversed(where))])
            except Exception:
                pass
        if during in ("worker_exit", "cosign_done"):
            self._safe_reset()

    def _safe_reset(self):
        """Back to a state where the plane can start a run again, whatever was half done."""
        self.proc = None
        self.worker_active = False
        self.cosign_running = False
        self.cosign_progress = ""
        self.asking = False
        self.paused = False
        for f in (STOP_FILE, PAUSE_FILE):
            try:
                f.unlink()
            except Exception:
                pass
        try:
            self._on_flight_stopped()
        except Exception:
            self.flying = False
            try:
                self.fly_btn.configure(state="normal", bg=SKY, fg=DEEP)
                self.stop_btn.configure(state="disabled", bg=PANEL, fg=RED)
                self.mode_box.configure(state="readonly")
            except Exception:
                pass

    def _pump_body(self):
        self._watch_worker()
        try:
            while True:
                kind, data = self.msgs.get_nowait()
                self._pump_kind = kind
                if kind in ("log", "step", "status", "worker_exit", "beat", "cosign_item", "cosign_done",
                            "paused", "resumed", "ask"):
                    self.last_msg_t = time.time()
                    if kind == "worker_exit":
                        self.silent_flagged = False
                if kind == "beat":
                    pass
                elif kind == "cosign_item":
                    self._add_result(data.get("label", "?"), data.get("result", "check"), data.get("why", ""))
                elif kind == "cosign_done":
                    self._cosign_finished(data)
                elif kind == "touched":
                    self._on_touched(data)
                elif kind == "paused":
                    if not self.paused:
                        self._mark_paused()
                elif kind == "drafts_result":
                    self._drafts_done(data)
                elif kind == "selfcheck_result":
                    self._show_selfcheck(data)
                elif kind == "screen_result":
                    self._screen_done(data)
                elif kind == "cue_event":
                    self._cue_event(data)
                elif kind == "cue_result":
                    self._cue_answer(data)
                elif kind == "cue_server_down":
                    with self._cue_lock:
                        if self.cue_proc is data:
                            self.cue_proc = None
                elif kind == "cue":
                    self._cue_request(data)
                elif kind == "stuck":
                    self.last_msg_t = time.time()
                    self._add_error(data.get("patient") or (self.current_patient.label if self.current_patient else ""),
                                    data.get("error", "No progress for a long time."), data.get("time"))
                    if self.current_patient and self.current_patient.status == "running":
                        self.current_patient.status = "skipped"
                        self.current_patient.reason = "Stuck: " + (data.get("step") or "no progress")
                        self._render()
                elif kind == "detail":
                    self.detail_buf.append(data.get("m", ""))
                elif kind == "log":
                    self._write_log(data["m"] if isinstance(data, dict) else str(data))
                elif kind == "step" and self.cosign_running:
                    self.cosign_progress = data["m"]
                    self.now_lbl.configure(text=data["m"])
                    self._update_badge()
                    self._write_log("> " + data["m"])
                elif kind == "step":
                    self.last_step = data["m"]
                    self.step_trail.append(data["m"])
                    try:
                        if self._trail_lbl is not None and self._trail_lbl.winfo_exists():
                            self._trail_lbl.configure(text=self._trail_text())
                    except Exception:
                        pass
                    self._update_badge()
                    who = self.current_patient.label if self.current_patient else ""
                    self.now_lbl.configure(text=f"{who}: {data['m']}" if who else data["m"])
                    self._write_log("> " + data["m"])
                elif kind == "status":
                    if self.current_patient:
                        st, msg = data["s"], data.get("m", "")
                        if st == "running":
                            self.step_trail = []
                            self._start_details(self.current_patient)
                        elif st in RESULT_STATES:
                            self._close_details(self.current_patient, st, msg)
                        self.current_patient.status = st
                        self.current_patient.reason = msg if st in ("skipped", "notfound", "notrun", "check") else ""
                        if st in RESULT_STATES:
                            self._add_result(self.current_patient.label, st, msg if msg not in ("finished", "found") else "")
                        self._render()
                elif kind == "ask":
                    self._write_log("? " + data["prompt"])
                    self._ask(data["prompt"])
                elif kind == "lights":
                    self.light_state.update(data)
                    for k, ok in data.items():
                        dot, lab, _ = self.lights[k]
                        dot.configure(fg=TEAL if ok else PEACH)
                elif kind == "light_why":
                    self._note_light_why(data)
                elif kind == "diag_done":
                    self._diag_done(data)
                elif kind == "worker_exit":
                    self._note_freeze()
                    self.proc = None
                    self.worker_active = False
                    self.paused = False
                    self.asking = False
                    d = getattr(self, "_ask_dialog", None)   # a question nobody can answer any more
                    if d is not None:
                        try:
                            d.destroy()
                        except Exception:
                            pass
                        self._ask_dialog = None
                    try:
                        STOP_FILE.unlink()
                    except FileNotFoundError:
                        pass
                    self.resume_btn.pack_forget()
                    try:
                        PAUSE_FILE.unlink()
                    except FileNotFoundError:
                        pass
                    if self.current_patient and self.current_patient.status == "running":
                        self.current_patient.status = "check"  # it stopped without reporting: never call that Done
                        self.current_patient.reason = "Autopilot stopped before reporting a result. Check this note."
                        self._add_result(self.current_patient.label, "check", self.current_patient.reason)
                    if self.detail_who is not None:  # ended without a result (stuck, stopped or crashed)
                        p = self.current_patient
                        self._close_details(p, p.status if p else "check",
                                            (p.reason if p else "") or f"Autopilot ended (exit code {data}).")
                    self.current_patient = None
                    if self.cosign_running:      # Co-Sign is one batch: never carry on into the queue
                        self._end_cosign()
                        continue
                    if self.mode.get() != "dry":
                        self._save_queue()
                    self._render()
                    if self.flying and not STOP_FILE.exists():
                        self.after(600, self._launch_next)
                    else:
                        self._on_flight_stopped()
        except queue.Empty:
            pass

    def _check_pause_minute(self):
        """Your rule (update 64): nothing waits more than a minute, a pause included. It resumes by itself 60 s
        after the last touch (another touch starts the minute again)."""
        if self.paused and self.worker_active and time.time() - getattr(self, "_paused_at", time.time()) > 60:
            self.detail_buf.append(f"{time.strftime('%H:%M:%S')}  resumed by itself after a minute paused")
            self._write_log("Resumed by itself after a minute paused.")
            self._resume_run()

    def _check_orphan(self):
        """If the worker process has ended but its 'ended' message never arrived, reset the window anyway."""
        p = self.proc
        if not self.worker_active:
            self._orphan_since = None
            return
        if p is None:   # "running" with no worker at all: nothing will ever end it, so reset after a few seconds
            since = getattr(self, "_orphan_since", None) or time.time()
            self._orphan_since = since
            if time.time() - since > 4:
                self._orphan_since = None
                self._safe_reset()
            return
        if p.poll() is None:
            self._orphan_since = None
            return
        since = getattr(self, "_orphan_since", None) or time.time()
        self._orphan_since = since
        if time.time() - since > 4:
            self._orphan_since = None
            self.msgs.put(("worker_exit", p.returncode))

    def _on_close(self):
        if getattr(self, "cue", None):
            self.cue.stop()
        proc = getattr(self, "cue_proc", None)
        if proc is not None and proc.poll() is None:
            try:
                proc.stdin.write('{"quit": true}\n')
                proc.stdin.flush()
                proc.kill()
            except Exception:
                pass
        if getattr(self, "guard", None):
            self.guard.stop()
        try:
            PAUSE_FILE.unlink()
        except FileNotFoundError:
            pass
        if self.worker_active and self.proc and self.proc.poll() is None:
            STOP_FILE.write_text("stop", encoding="utf-8")
            self.after(2000, lambda: (self._force_stop(), self.destroy()))
            return
        self.destroy()


STARTUP_ERROR_FILE = HERE / "startup_error.txt"


def _show_startup_error(text):
    """Started from the .bat file there is no console, so a crash would otherwise vanish without a trace:
    save it and show it in a message box (update 57)."""
    try:
        STARTUP_ERROR_FILE.write_text(f"Autopilot update {APP_VERSION} could not start ({time.strftime('%Y-%m-%d %H:%M:%S')})\n\n"
                                      + text, encoding="utf-8")
    except Exception:
        pass
    try:
        import ctypes
        last = [ln for ln in text.strip().splitlines() if ln.strip()][-6:]
        ctypes.windll.user32.MessageBoxW(
            None, f"Autopilot (update {APP_VERSION}) couldn't start.\n\n" + "\n".join(last)
            + f"\n\nThe full message is saved in:\n{STARTUP_ERROR_FILE}\nPlease send that file to Claude.",
            "Raintree Autopilot", 0x10)
    except Exception:
        pass


def _record_callback_error(*exc):
    """An error inside the running window (a button, a timer): written down instead of vanishing."""
    import traceback
    try:
        with open(HERE / "window_errors.txt", "a", encoding="utf-8") as fh:
            fh.write(f"\n[{time.strftime('%Y-%m-%d %H:%M:%S')}, update {APP_VERSION}]\n" + "".join(traceback.format_exception(*exc)))
    except Exception:
        pass


if __name__ == "__main__":
    import traceback
    try:
        if appicon is not None:
            appicon.use_own_app_id()   # before the first window: Autopilot gets its own taskbar button and pin
        app_window = FloatingBarApp()
        app_window.report_callback_exception = _record_callback_error
        try:
            STARTUP_ERROR_FILE.unlink()   # started fine: an old error file would only mislead
        except Exception:
            pass
        app_window.mainloop()
    except Exception:
        _show_startup_error(traceback.format_exc())

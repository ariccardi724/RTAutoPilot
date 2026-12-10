"""
Raintree Autopilot
Clicks, checks boxes and fills fields in a Windows desktop EMR, driven by a
recipe file (which controls to touch) and a note file (what to put in them).

Commands
  python autopilot.py inspect --recipe recipe.json           hover to identify controls
  python autopilot.py inspect --recipe recipe.json --dump    write every control to controls.txt
  python autopilot.py run --recipe recipe.json --note note.json --mode dry|step|run
  python autopilot.py run --recipe recipe.json --note clipboard --mode step
  python autopilot.py inspect --recipe recipe.json --color   show the color under the mouse
  python autopilot.py run --recipe recipe.visit-start-by-name.json --patient "John D"
  python autopilot.py cosign --recipe recipe.visit-start-by-name.json --mode dry|step|run

Safety
  - The note workflows never sign, finalize or submit. Recipes that target those controls are rejected.
  - The one exception is the separate 'cosign' command (cosign.py), which you start on purpose: it signs off
    only the notes you ticked in Raintree's Draft Clinical Documents list, after one confirmation.
  - Press Esc, or move the mouse to the top-left corner of the main screen, to stop.
  - Note text is not written to the log. The clipboard is cleared when the run ends.
"""

import argparse
import contextlib
import json
import logging
import os
import re
import urllib.request
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace


def _set_dpi_awareness():
    """Use real pixels on every monitor, so clicks land in the right place even when
    the two screens use different scaling (e.g. laptop 150%, monitor 100%)."""
    if sys.platform != "win32":
        return
    import ctypes
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)  # per-monitor
    except Exception:
        try:
            ctypes.windll.user32.SetProcessDPIAware()
        except Exception:
            pass


_set_dpi_awareness()


def grab(region=None):
    """Screenshot of (left, top, width, height) in desktop coordinates, on any monitor."""
    try:
        from PIL import ImageGrab
        if region is None:
            return ImageGrab.grab(all_screens=True)
        l, t, w, h = region
        return ImageGrab.grab(bbox=(l, t, l + w, t + h), all_screens=True)
    except Exception:
        import pyautogui
        return pyautogui.screenshot(region=region)


def esc_pressed():
    if sys.platform != "win32":
        return False
    try:
        import ctypes
        return bool(ctypes.windll.user32.GetAsyncKeyState(0x1B) & 0x8000)
    except Exception:
        return False

# ---------------------------------------------------------------- settings

FORBIDDEN = re.compile(r"\b(sign|signature|finali[sz]e|submit|e-?sign|attest)\b", re.I)
ACTIONS = {"focus_window", "switch_window", "click", "double_click", "check", "uncheck",
           "type", "select", "key", "image_click", "click_color", "double_click_color",
           "double_click_patient", "verify_patient", "check_done_column", "reword",
           "wait", "pause",
           "click_text", "check_text", "select_text", "reword_box", "done_from_previous", "answer_popup", "back_to_dashboard", "go_to_drafts", "save_and_exit", "save_and_return", "check_skipped_charges", "read_back_charges", "clear_popups"}
TARGET_KEYS = {"title", "title_re", "auto_id", "control_type", "class_name", "found_index"}
TOKEN = re.compile(r"\{(\w+)(?::([\w-]+))?\}")

logging.basicConfig(
    filename="autopilot.log",
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s",
)
log = logging.getLogger("autopilot")

# Update 54: autopilot.log never holds a patient's name. Each name part Autopilot learns (the queue's first name,
# the full name read off the note) is written as its initial, e.g. "opened J. M.'s Daily Note".
_PRIVATE_NAMES = set()


def private_name(*names):
    for n in names:
        for part in re.split(r"[\s,]+", str(n or "")):
            if len(part) > 1 and part.isalpha():
                _PRIVATE_NAMES.add(part)


def mask_private(text):
    if not _PRIVATE_NAMES:
        return text
    rx = r"\b(" + "|".join(re.escape(p) for p in sorted(_PRIVATE_NAMES, key=len, reverse=True)) + r")\b"
    return re.sub(rx, lambda m: m.group(0)[0] + ".", str(text), flags=re.I)


class _MaskNames(logging.Filter):
    def filter(self, record):
        try:
            record.msg = mask_private(record.getMessage())
            record.args = None
        except Exception:
            pass
        return True


for _h in logging.getLogger().handlers:
    _h.addFilter(_MaskNames())


def _file_handler():
    for h in logging.getLogger().handlers:
        if isinstance(h, logging.FileHandler):
            return h
    return None


def log_mark():
    """Where autopilot.log ends now (a byte position), so one patient's lines can be erased later."""
    h = _file_handler()
    try:
        h.flush()
        return os.path.getsize(h.baseFilename)
    except Exception:
        return None


def log_forget_since(mark):
    """Erase everything written to autopilot.log since mark (a note that saved and exited properly
    keeps nothing about it in the log, as you asked in update 50)."""
    h = _file_handler()
    if h is None or mark is None:
        return False
    h.acquire()
    try:
        h.flush()
        if h.stream is not None:
            h.stream.buffer.truncate(mark)
        return True
    except Exception:
        return False
    finally:
        h.release()


class StepError(Exception):
    pass


class Abort(Exception):
    pass


class Stuck(StepError):
    """Raised inside a step once the watchdog has decided nothing has moved for too long."""


class StuckWatch:
    """Notices when Autopilot has made no progress for a while (default 1 minute).

    Progress means a step starting or anything Autopilot reports (every action prints a line).
    Time spent waiting for the person to answer a question does not count. When the limit is
    reached the watchdog records which patient and step it was, the current step is cancelled the
    next time Autopilot checks (so the queue moves on to the next patient), and if Autopilot is
    frozen so hard that it never checks, the whole run is ended a few minutes later so the Autopilot
    window can show what happened."""

    def __init__(self, minutes=1, grace_minutes=2, clock=time.monotonic, poll=5):
        self.limit, self.grace, self.clock, self.poll = minutes * 60, grace_minutes * 60, clock, poll
        self.context = lambda: ("", "")
        self.paused = 0
        self._thread = None
        self.hang_file = None      # hang_report.txt: where Python itself writes where it was if it freezes
        self.hang_after = 90
        self.hang_exit = False     # Co-Sign (update 64): after writing where it froze, end the process too
        self._armed_at = None
        self.reset()

    def arm_hang(self, extra=0):
        """(Re)start the freeze recorder. It runs inside Python itself, so it still works when Autopilot is
        frozen so hard that this watchdog can't run (which is what happened in update 49)."""
        if self.hang_file is None:
            return
        try:
            import faulthandler
            if self.paused:
                faulthandler.cancel_dump_traceback_later()
                return
            faulthandler.dump_traceback_later(self.hang_after + max(0, extra), repeat=not self.hang_exit,
                                              file=self.hang_file, exit=self.hang_exit)
            self._armed_at = self.clock()
        except Exception:
            pass

    def configure(self, minutes, grace_minutes=5):
        self.limit, self.grace = minutes * 60, grace_minutes * 60

    def reset(self):
        self.last = self.clock()
        self.last_msg = ""
        self.fired_at = None
        self.info = None
        self.raised = False
        self.hard_done = False

    def beat(self, msg=None):
        if self._thread is not None and threading.current_thread() is self._thread:
            return  # the watchdog's own reports are not progress
        self.last = self.clock()
        if self.hang_file is not None and (self._armed_at is None or self.last - self._armed_at > 5):
            self.arm_hang()
        if msg:
            self.last_msg = str(msg).strip()[:140]
        if self.raised:  # the stuck step was cancelled and Autopilot is moving again
            self.fired_at, self.info, self.raised, self.hard_done = None, None, False, False

    def bump(self, seconds):
        """Allow this much extra quiet time (for one known-slow call, such as the rewording model)."""
        self.last = self.clock() + seconds
        self.arm_hang(seconds)

    def pause(self):
        self.paused += 1
        self.arm_hang()

    def resume(self):
        self.paused = max(0, self.paused - 1)
        self.last = self.clock()
        self.arm_hang()

    def check(self):
        """'stuck' the first time the limit is passed, 'hard' if still nothing after the grace period."""
        if self.limit <= 0 or self.paused:
            return None
        now = self.clock()
        if self.fired_at is None:
            if now - self.last < self.limit:
                return None
            patient, step = self.context()
            mins = int((now - self.last) // 60)
            self.fired_at = now
            self.info = {"patient": patient, "step": step, "minutes": mins, "hard": False,
                         "last": self.last_msg,
                         "error": f"No progress for {mins} minutes during \"{step or 'an unknown step'}\"."
                                  + (f" Last thing done: {self.last_msg}" if self.last_msg else "")}
            return "stuck"
        if not self.hard_done and now - self.fired_at >= self.grace and self.last <= self.fired_at:
            self.hard_done = True
            self.info = dict(self.info, hard=True,
                             error=self.info["error"] + " Autopilot did not respond when asked to move on, so it was ended.")
            return "hard"
        return None

    def take_abort(self):
        """Called from failsafe(): the stuck report, once, so the current step can be cancelled."""
        if self.info and self.fired_at is not None and not self.raised and not self.info.get("hard"):
            self.raised = True
            return self.info
        return None

    def start(self, context, on_stuck, on_hard):
        if self.limit <= 0 or self._thread is not None:
            return
        self.context = context

        def loop():
            while True:
                time.sleep(self.poll)
                try:
                    what = self.check()
                    if what == "stuck":
                        on_stuck(self.info)
                    elif what == "hard":
                        on_hard(self.info)
                        return
                except Exception:
                    pass
        self._thread = threading.Thread(target=loop, daemon=True)
        self._thread.start()


WATCH = StuckWatch(minutes=1)

OK_RX = re.compile(r"^\s*&?\s*(ok|okay)\s*\.?\s*$", re.I)
OK_LIKE_RX = re.compile(r"^\s*&?\s*(close|continue|accept|proceed|dismiss|got\s+it|done)\s*\.?\s*$", re.I)


def pick_popup_button(labels, extra=None):
    """Which button to press on a pop-up: OK first, then any the recipe names (popup_buttons), then
    Close / Continue style buttons. Yes, No and Cancel are never picked here. Returns an index or None."""
    rxs = [OK_RX] + ([re.compile(extra, re.I)] if extra else []) + [OK_LIKE_RX]
    for rx in rxs:
        for i, t in enumerate(labels):
            if rx.match(t or ""):
                return i
    return None


def window_alive(h):
    if sys.platform != "win32" or not h:
        return False
    import ctypes
    u = ctypes.windll.user32
    return bool(u.IsWindow(h) and u.IsWindowVisible(h))


def say(msg):
    WATCH.beat(msg)
    print(msg, flush=True)


# ---------------------------------------------------------------- recipe + note

APP_VERSION = "70"   # the update number, shown in the window and in the diagnostic report

# ---------------------------------------------------------------- your own settings (updates never overwrite them)

LOCAL_SETTINGS = "settings.local.json"
LOCAL_KEYS = ("window", "settings", "reword")   # the parts of the recipe your own file may change (never the steps)


def deep_merge(base, over):
    """`over` wins. Dictionaries are merged key by key; anything else (lists, numbers, text) is replaced."""
    out = dict(base or {})
    for k, v in (over or {}).items():
        out[k] = deep_merge(out[k], v) if isinstance(v, dict) and isinstance(out.get(k), dict) else v
    return out


def read_local(folder):
    """Your own settings (settings.local.json in the Autopilot folder). Updates never include this file."""
    try:
        d = json.loads((Path(folder) / LOCAL_SETTINGS).read_text(encoding="utf-8"))
        return {k: v for k, v in d.items() if k in LOCAL_KEYS or k == "ui" or k.startswith("_")} if isinstance(d, dict) else {}
    except FileNotFoundError:
        return {}
    except Exception:
        return {}


def write_local(folder, changes):
    """Merge `changes` into settings.local.json, creating it if needed. Safe to call often."""
    p = Path(folder) / LOCAL_SETTINGS
    cur = read_local(folder)
    if not cur:
        cur = {"_readme": "Your own Autopilot settings. Updates never replace this file. Anything here wins over the recipe."}
    new = deep_merge(cur, changes)
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(new, indent=2), encoding="utf-8")
    os.replace(tmp, p)
    return new


def read_recipe(path):
    """The recipe with your own settings (settings.local.json) laid over it. Only window, settings and reword can be
    changed that way, so updated steps always come through."""
    recipe = json.loads(Path(path).read_text(encoding="utf-8"))
    local = read_local(Path(path).resolve().parent)
    return deep_merge(recipe, {k: v for k, v in local.items() if k in LOCAL_KEYS})


# ---------------------------------------------------------------- audit log (what was touched; no patient names)

REASON_CODES = [("ambiguous_name", r"two patients match"), ("not_found", r"not found in draft|no daily note draft|only in signed off"),
                ("prior_notes", r"prior notes"), ("box_not_reached", r"could not get into"), ("charges_zero", r"charges show zero"),
                ("charges_unconfirmed", r"not confirmed|totals were not"), ("eight_minute", r"8-minute"),
                ("skipped_item_charged", r"skipped item still shows"), ("skip_matched_nothing", r"nothing was skipped"),
                ("looks_copied", r"same as another patient"), ("stuck", r"\bstuck\b|no progress"), ("touched", r"mouse or keyboard"),
                ("save_return_missing", r"save and return to note was not found"), ("not_saved", r"could not see the note on screen to save"),
                ("reword_kept_original", r"kept the original"), ("popup", r"pop-up would not close"), ("unknown_skip", r"is not defined in the recipe")]


def reason_codes(text):
    """Short codes for why a patient needs a look, so the audit log never holds message text (which can contain names)."""
    found = sorted({code for code, rx in REASON_CODES if re.search(rx, text or "", re.I)})
    return found or (["other"] if (text or "").strip() and (text or "").strip() not in ("finished", "found") else [])


def write_audit(folder, record, keep_days=90):
    """Append one line per note to audit/YYYY-MM-DD.jsonl (local only). Patients appear only as a salted code."""
    d = Path(folder) / "audit"
    d.mkdir(exist_ok=True)
    salt_f = d / ".salt"
    if not salt_f.exists():
        import secrets
        salt_f.write_text(secrets.token_hex(8), encoding="utf-8")
    now = time.time()
    for f in d.glob("*.jsonl"):
        try:
            if now - f.stat().st_mtime > keep_days * 86400:
                f.unlink()
        except OSError:
            pass
    with open(d / (time.strftime("%Y-%m-%d") + ".jsonl"), "a", encoding="utf-8") as out:
        out.write(json.dumps(record) + "\n")


def audit_ref(folder, name):
    """A short code that is the same for one patient every time, but can't be turned back into the name."""
    import hashlib
    try:
        salt = (Path(folder) / "audit" / ".salt").read_text(encoding="utf-8").strip()
    except OSError:
        salt = ""
    return "p-" + hashlib.sha1((salt + (name or "").lower()).encode()).hexdigest()[:8]


LIGHT_REWORD = (" Make only light changes: keep the same sentences in the same order and swap a few words or phrases for "
                "plain synonyms, so the note stays close to the clinician's own wording.")


def load_recipe(path):
    recipe = read_recipe(path)   # recipe + your own settings.local.json
    if "window" not in recipe or "title_re" not in recipe["window"]:
        sys.exit("Recipe needs window.title_re, e.g. \".*Raintree.*\"")
    problems = []
    for n, step in enumerate(recipe.get("steps", []) + recipe.get("after_each_note", []), 1):
        act = step.get("action")
        if act is None:
            continue  # comment-only step
        if act not in ACTIONS:
            problems.append(f"step {n}: unknown action '{act}'")
        tgt = {**step.get("target", {}), **step.get("grid", {})}
        bad = set(tgt) - TARGET_KEYS
        if bad:
            problems.append(f"step {n}: unknown target keys {sorted(bad)}")
        searchable = " ".join(str(v) for v in tgt.values()) + " " + " ".join(
            str(step.get(k, "")) for k in ("image", "text", "label", "option", "heading"))
        if FORBIDDEN.search(searchable):
            problems.append(f"step {n}: targets a sign/finalize/submit control. "
                            "Autopilot never signs notes; the clinician does that.")
    if problems:
        sys.exit("Recipe rejected:\n  " + "\n  ".join(problems))
    return recipe


def load_note(arg):
    if not arg:
        return {"sections": {}, "interventions": []}
    if arg == "clipboard":
        import pyperclip
        raw = pyperclip.paste()
    else:
        raw = Path(arg).read_text(encoding="utf-8")
    try:
        note = json.loads(raw)
    except json.JSONDecodeError:
        sys.exit("Note is not valid JSON. In the note assistant, use 'Copy for Autopilot' first.")
    if "sections" not in note:
        sys.exit("Note JSON has no 'sections'. Export it from the note assistant.")
    return note


def fill(template, note):
    """Replace {S} {O} {A} {P} {visitType} {min:ther-ex} {units:manual} {detail:gait} ..."""
    ivs = {i["id"]: i for i in note.get("interventions", [])}

    def rep(m):
        key, arg = m.group(1), m.group(2)
        if arg:
            iv = ivs.get(arg)
            return "" if iv is None else str(iv.get(key, ""))
        if key in note.get("sections", {}):
            return note["sections"][key] or ""
        return str(note.get(key, ""))

    return TOKEN.sub(rep, str(template))


def should_run(step, note):
    cond = step.get("when")
    if not cond:
        return True
    negate = cond.startswith("!")
    name = cond.lstrip("!")
    ivs = {i["id"] for i in note.get("interventions", [])}
    present = (name in ivs or bool(note.get(name))
               or bool(note.get("sections", {}).get(name)))
    return not present if negate else present


def describe(step):
    tgt = step.get("target")
    if tgt:
        return ", ".join(f"{k}={v}" for k, v in tgt.items())
    if step.get("image"):
        return f"image {step['image']}"
    if "color" in step:
        return f"color {step['color']}"
    return ""


def esc_keys(text):
    return re.sub(r"([+^%~(){}\[\]])", r"{\1}", text)


def toggle_state(el):
    """1 = checked, 0 = unchecked, None = can't tell."""
    try:
        return el.get_toggle_state()
    except Exception:
        pass
    try:
        return int(el.iface_toggle.CurrentToggleState)
    except Exception:
        return None


def cell_text(el):
    for get in (lambda: el.element_info.name, lambda: el.iface_value.CurrentValue,
                lambda: el.window_text()):
        try:
            t = (get() or "").strip()
            if t:
                return t
        except Exception:
            continue
    return ""


def cell_truthy(els):
    """True if a cell shows a checked box, a check mark, a date, or other 'yes' text."""
    for e in els:
        st = toggle_state(e)
        if st == 1:
            return True
        if st == 0:
            continue
        t = cell_text(e).strip().lower()
        if not t or re.search(r"\brow\s*\d+", t) or t.startswith("prev"):
            continue
        if t not in ("false", "no", "0", "unchecked", "off", "n"):
            return True
    return False


def parse_skips(ans, n):
    skip = set()
    for part in re.split(r"[,\s]+", ans.strip()):
        if not part:
            continue
        if "-" in part:
            a, b = part.split("-", 1)
            skip.update(range(int(a), int(b) + 1))
        else:
            skip.add(int(part))
    return {k for k in skip if 1 <= k <= n}


def review_list(names, title):
    """Show the activities and let the clinician skip any. Returns the kept names."""
    say(f"\n  {title}")
    for k, nm in enumerate(names, 1):
        say(f"    {k:>2}. {nm}")
    while True:
        ans = input("  Enter = mark all Done, or numbers to skip (e.g. 2,5 or 3-4), q = quit: ")
        if ans.strip().lower() == "q":
            raise Abort("Stopped by user.")
        try:
            skip = parse_skips(ans, len(names))
            return [nm for k, nm in enumerate(names, 1) if k not in skip]
        except ValueError:
            say("  Use numbers separated by commas, like 2,5.")


MONTHS = r"(jan|feb|mar|apr|may|jun|jul|aug|sep|sept|oct|nov|dec)[a-z]*\.?"
# Full dates anywhere; a short date like 10/6 only at the start of a line (the typed note date),
# so pain scores like 4/10 are not mistaken for dates.
DATE_RX = re.compile(
    rf"(\b\d{{1,2}}[/-]\d{{1,2}}[/-]\d{{2,4}}\b|\b{MONTHS}\s+\d{{1,2}}(?:st|nd|rd|th)?(?:,?\s+\d{{4}})?\b"
    rf"|(?m:^\s*\d{{1,2}}[/-]\d{{1,2}}\b))", re.I)
PHI_RX = [re.compile(r"\b\d{3}-\d{2}-\d{4}\b"), re.compile(r"\b\d{3}[-.\s]\d{3}[-.\s]\d{4}\b"),
          re.compile(r"\b[\w.+-]+@[\w-]+\.[\w.]+\b")]
NEGATIONS = re.compile(r"\b(no|not|denies|denied|without|absent|negative|unable|never|none)\b", re.I)
SIDES = ("left", "right", "bilateral", "bilat")

REWORD_PROMPT = (
    "You reword physical therapy note text so it is not a copy of earlier notes. "
    "Say exactly the same thing in different words. Keep every fact, number, measurement, "
    "body part, body side, symptom, negation and patient report. Do not add, remove, "
    "soften or infer anything. Keep a similar length and a professional clinical tone. "
    "Placeholders like [[DATE1]] or [[NAME2]] must appear exactly as written. "
    "Reply with only the reworded text."
)


def protect(text, patient):
    """Swap dates, the patient's name and identifiers for placeholders before rewording."""
    tokens = {}

    def swap(rx, label, t):
        def r(m):
            key = f"[[{label}{len(tokens) + 1}]]"
            tokens[key] = m.group(0)
            return key
        return rx.sub(r, t)

    t = swap(DATE_RX, "DATE", text)
    for rx in PHI_RX:
        t = swap(rx, "ID", t)
    if patient:
        t = swap(patient_regex(*patient), "NAME", t)
        t = swap(re.compile(rf"(?i)\b{re.escape(patient[0])}\b"), "NAME", t)
    return t, tokens


def restore(text, tokens):
    for k, v in tokens.items():
        text = text.replace(k, v)
    return text


def facts_kept(orig, new, tokens):
    """Reject a rewording that drops a placeholder, number, body side or negation."""
    problems = [f"lost {k}" for k in tokens if k not in new]
    nums = lambda t: sorted(re.findall(r"\d+(?:\.\d+)?", re.sub(r"\[\[\w+\]\]", "", t)))
    from collections import Counter
    missing = Counter(nums(orig)) - Counter(nums(new))
    if missing:
        problems.append("numbers changed: " + ", ".join(missing))
    for side in SIDES:
        if re.search(rf"\b{side}\b", orig, re.I) and not re.search(rf"\b{side}\b", new, re.I):
            problems.append(f"'{side}' missing")
    if NEGATIONS.search(orig) and not NEGATIONS.search(new):
        problems.append("a negation (no / not / denies) was dropped")
    added = invented_terms(orig, new)
    if added:
        problems.append("added " + ", ".join(added) + " (not in the original)")
    extra = Counter(nums(new)) - Counter(nums(orig))
    if extra:
        problems.append("numbers added: " + ", ".join(extra))
    if len(new) < 0.6 * len(orig) or len(new) > 1.6 * len(orig):
        problems.append("length changed too much")
    return problems


def call_model(text, cfg):
    WATCH.bump(cfg.get("timeout", 180) + 15)  # the model can be quiet for a long time (first load); not "stuck"
    backend = cfg.get("backend", "ollama")
    light = str(cfg.get("strength", "standard")).lower() == "light"   # Light: stay close to the clinician's own wording
    system = REWORD_PROMPT + (LIGHT_REWORD if light else "")
    if backend == "anthropic":
        key = os.environ.get("ANTHROPIC_API_KEY")
        if not key:
            raise StepError("ANTHROPIC_API_KEY is not set. See the README.")
        body = {"model": cfg.get("model", "claude-haiku-5-5"), "max_tokens": 1500,
                "temperature": cfg.get("temperature", 0.4 if light else 0.8), "system": system,
                "messages": [{"role": "user", "content": text}]}
        req = urllib.request.Request(
            "https://api.anthropic.com/v1/messages", data=json.dumps(body).encode(),
            headers={"x-api-key": key, "anthropic-version": "2023-06-01",
                     "content-type": "application/json"})
        with urllib.request.urlopen(req, timeout=90) as r:
            data = json.load(r)
        return "".join(b.get("text", "") for b in data.get("content", []) if b.get("type") == "text").strip()
    if backend == "ollama":
        body = {"model": cfg.get("ollama_model", "llama3.1:8b"), "system": system,
                "prompt": text, "stream": False,
                "keep_alive": cfg.get("keep_alive", "30m"),
                "options": {"temperature": cfg.get("temperature", 0.4 if light else 0.8)}}
        req = urllib.request.Request(
            cfg.get("ollama_url", "http://localhost:11434") + "/api/generate",
            data=json.dumps(body).encode(), headers={"content-type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=cfg.get("timeout", 180)) as r:
                return json.load(r).get("response", "").strip()
        except OSError as e:
            raise StepError(f"Ollama isn't answering at {cfg.get('ollama_url', 'http://localhost:11434')}. "
                            f"Is it running? ({e})")
    raise StepError(f"Unknown reword backend {backend!r}. Use 'ollama' or 'anthropic'.")


CHATTER_START = re.compile(r"^\s*(here\s+is|here's|sure|certainly|reworded|rewritten|revised)\b[^\n]*:\s*\n+", re.I)
CHATTER_END = re.compile(r"\n+\s*[\(\[]?\s*(note|i\s+(have|kept|made|changed)|this\s+(version|rewording))\b.*$", re.I | re.S)


def clean_model_text(out):
    out = out.strip()
    out = CHATTER_START.sub("", out, count=1)
    out = CHATTER_END.sub("", out)
    out = out.strip()
    if len(out) > 1 and out[0] == out[-1] and out[0] in "\"'":
        out = out[1:-1].strip()
    return out


LEAD_DATE = re.compile(r"^\s*\d{1,2}[/.-]\d{1,2}[/.-]\d{2,4}\s*[:\-\u2013\u2014]?\s*")


def long_date(d):
    """'10-09-26' or '10/09/2026' -> '10/09/2026'."""
    m = re.match(r"^\s*(\d{1,2})[/.-](\d{1,2})[/.-](\d{2,4})", d or "")
    if not m:
        return None
    mm, dd, yy = m.groups()
    yy = int(yy)
    yy = yy + 2000 if yy < 100 else yy
    return f"{int(mm):02d}/{int(dd):02d}/{yy}"


BLOCK_RX = (r"complete\s+(all\s+|the\s+|your\s+)?(prior|previous)|please\s+complete|must\s+(first\s+)?(be\s+)?complete"
            r"|(prior|previous)\s+notes?\s+(must|need|are|is|has|have)\b")


def is_message_line(t, rx):
    """A message such as 'Please complete prior notes first', not a button such as 'View All Previous Notes'."""
    return bool(re.search(rx, t, re.I)) and not re.search(r"\bview\b", t, re.I)


def prewarm_model(cfg):
    """Start loading the rewording model in the background so the first note isn't slow."""
    import threading

    def go():
        try:
            call_model("Reply with OK.", {**cfg, "timeout": 300, "attempts": 1})
        except Exception:
            pass
    threading.Thread(target=go, daemon=True).start()


DEFAULT_READBACK = {"enabled": True, "total_time": r"Total\s+Time\D{0,15}(\d+)",
                    "units": r"(?:Total\s+)?(?:Timed\s+)?Units\D{0,15}(\d+)", "eight_minute_rule": False}
DEFAULT_SIMILARITY = {"enabled": True, "max": 0.7, "min_words": 8}
DEFAULT_SHOTS = {"enabled": True, "keep_days": 3, "folder": "failure_shots"}


# ---------------------------------------------------------------- guards against invented content / cloned notes

BODY_WORDS = ["low back", "lower back", "upper back", "mid back", "back pain", "back stiffness", "knee", "hip", "shoulder",
              "ankle", "elbow", "wrist", "hand", "foot", "feet", "neck", "lumbar", "cervical", "thoracic", "spine",
              "hamstring", "quadricep", "quad", "calf", "calves", "groin", "thigh", "shin", "forearm", "bicep", "tricep",
              "glute", "gluteal", "heel", "toe", "finger", "thumb", "jaw", "rib", "pelvis", "pelvic", "rotator cuff",
              "achilles", "patella", "scapula", "sacrum", "tailbone", "arm", "leg"]
MED_WORDS = ["ibuprofen", "motrin", "advil", "tylenol", "acetaminophen", "naproxen", "aleve", "aspirin", "gabapentin",
             "tramadol", "oxycodone", "hydrocodone", "percocet", "vicodin", "morphine", "prednisone", "meloxicam",
             "cyclobenzaprine", "flexeril", "baclofen", "lyrica", "celebrex", "diclofenac", "voltaren", "methocarbamol",
             "robaxin", "medrol", "steroid", "cortisone", "injection", "narcotic", "opioid", "muscle relaxer",
             "pain medication", "medication", "pill"]
BODY_RX = re.compile(r"\b(?:" + "|".join(sorted(BODY_WORDS, key=len, reverse=True)) + r")(?:s|es)?\b", re.I)
MED_RX = re.compile(r"\b(?:" + "|".join(sorted(MED_WORDS, key=len, reverse=True)) + r")(?:s|es)?\b", re.I)
DOSE_RX = re.compile(r"\b\d+(?:\.\d+)?\s*(?:mg|mcg|ml|cc|units?)\b", re.I)
_IRREGULAR = {"feet": "foot", "calves": "calf"}


def _singular(t):
    t = re.sub(r"\s+", " ", t.lower().strip())
    if t in _IRREGULAR:
        return _IRREGULAR[t]
    for suf in ("es", "s"):
        if t.endswith(suf) and t[:-len(suf)] in BODY_WORDS + MED_WORDS:
            return t[:-len(suf)]
    return t


def term_set(text):
    """Body parts, medicines and doses named in a piece of text."""
    out = {_singular(m.group(0)) for m in BODY_RX.finditer(text)}
    out |= {_singular(m.group(0)) for m in MED_RX.finditer(text)}
    out |= {re.sub(r"\s+", "", m.group(0).lower()) for m in DOSE_RX.finditer(text)}
    return out


def invented_terms(orig, new):
    """Body parts / medicines / doses the new wording names that the original did not."""
    return sorted(term_set(new) - term_set(orig))


def norm_words(text):
    t = re.sub(r"\[\[\w+\]\]", " ", text.lower())
    return re.findall(r"[a-z0-9']+", t)


def shingles(words, n=3):
    import zlib
    return {zlib.crc32(" ".join(words[i:i + n]).encode()) for i in range(max(0, len(words) - n + 1))}


def jaccard(a, b):
    return len(a & b) / len(a | b) if a and b else 0.0


class SimilarityStore:
    """Notices near-identical notes written for different patients on the same day.

    It remembers only a fingerprint of each reworded note (numbers made from 3-word runs): no readable
    text and no names. Patients are told apart by a salted hash, never by name. The file is emptied each
    new day. Reworded text has its names and dates masked first, so only the wording is compared."""

    def __init__(self, path, today=None):
        self.path = Path(path)
        self.today = today or time.strftime("%Y-%m-%d")
        self.data = {"salt": "", "day": self.today, "items": []}
        try:
            d = json.loads(self.path.read_text(encoding="utf-8"))
            if isinstance(d, dict):
                self.data["salt"] = d.get("salt", "")
                if d.get("day") == self.today:
                    self.data["items"] = d.get("items", [])
        except Exception:
            pass
        if not self.data["salt"]:
            import secrets
            self.data["salt"] = secrets.token_hex(8)

    def who(self, name):
        import hashlib
        return hashlib.sha1((self.data["salt"] + name.lower()).encode()).hexdigest()[:10]

    def check_and_add(self, section, name, words, limit=0.7, n=3):
        """Returns the highest similarity to another patient's note for this section today (0..1), and remembers this one."""
        who, fp = self.who(name), shingles(words, n)
        best = 0.0
        for it in self.data["items"]:
            if it["s"] == section and it["w"] != who:
                best = max(best, jaccard(fp, set(it["h"])))
        self.data["items"] = [it for it in self.data["items"] if not (it["s"] == section and it["w"] == who)][-400:]
        self.data["items"].append({"s": section, "w": who, "h": sorted(fp)})
        try:
            self.path.write_text(json.dumps(self.data), encoding="utf-8")
        except Exception:
            pass
        return best


def eight_minute_units(minutes):
    """Medicare's 8-minute rule: 8-22 min = 1 unit, 23-37 = 2, 38-52 = 3, and so on."""
    return 0 if minutes < 8 else (minutes + 7) // 15


def prune_failure_shots(folder, keep_days=3, now=None):
    """Delete failure screenshots older than keep_days. Returns how many were removed."""
    now = now or time.time()
    removed = 0
    p = Path(folder)
    if not p.is_dir():
        return 0
    for f in p.glob("fail_*.png"):
        try:
            if now - f.stat().st_mtime > keep_days * 86400:
                f.unlink()
                removed += 1
        except OSError:
            pass
    return removed


# ---------------------------------------------------------------- screen / window facts (no patient data)

def windows_of_exe(exe):
    """Visible top-level windows of a program file name: [(hwnd, maximized, minimized)]. Windows only."""
    if sys.platform != "win32" or not exe:
        return []
    import ctypes
    from ctypes import wintypes
    user32, kernel32 = ctypes.windll.user32, ctypes.windll.kernel32
    want = re.split(r"[\\/]", exe)[-1].lower()
    out = []
    proc = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

    def cb(h, _):
        if not user32.IsWindowVisible(h):
            return True
        pid = wintypes.DWORD()
        user32.GetWindowThreadProcessId(h, ctypes.byref(pid))
        hp = kernel32.OpenProcess(0x1000, False, pid.value)
        if not hp:
            return True
        n = wintypes.DWORD(520)
        buf = ctypes.create_unicode_buffer(520)
        ok = kernel32.QueryFullProcessImageNameW(hp, 0, buf, ctypes.byref(n))
        kernel32.CloseHandle(hp)
        if ok and re.split(r"[\\/]", buf.value)[-1].lower() == want:
            r = wintypes.RECT()
            user32.GetWindowRect(h, ctypes.byref(r))
            if (r.right - r.left) > 200 and (r.bottom - r.top) > 150:  # skip tiny helper windows
                out.append((int(h), bool(user32.IsZoomed(h)), bool(user32.IsIconic(h))))
        return True

    user32.EnumWindows(proc(cb), 0)
    return out


def scaling_warnings(actual, chosen):
    """What to say about display scaling: only a mismatch with your choice, or a scaling above what's been used."""
    if actual and chosen.isdigit() and int(chosen) != actual:
        return [f"Raintree's screen is at {actual}% scaling, but Autopilot's Scaling choice is {chosen}%. "
                f"Set the Scaling choice on the panel to {actual}% (or Auto)."]
    if actual and actual > 150:
        return [f"Raintree's screen is at {actual}% scaling. Autopilot has been used at 100% to 150%; "
                "above that, text reading hasn't been tried."]
    return []


def screen_report(recipe=None):
    """Display scaling, screen size and whether Raintree is open and maximized.
    {'scale': 125 or None, 'width', 'height', 'monitors', 'raintree_open': bool|None, 'maximized': bool|None, 'warnings': [...]}"""
    rep = {"scale": None, "width": None, "height": None, "monitors": None, "raintree_open": None, "maximized": None, "warnings": []}
    if sys.platform == "win32":
        try:
            import ctypes
            u = ctypes.windll.user32
            try:
                rep["scale"] = int(round(u.GetDpiForSystem() * 100 / 96))
            except Exception:
                rep["scale"] = int(ctypes.windll.shcore.GetScaleFactorForDevice(0))
            rep["width"], rep["height"], rep["monitors"] = u.GetSystemMetrics(0), u.GetSystemMetrics(1), u.GetSystemMetrics(80)
        except Exception:
            pass
        exe = ((recipe or {}).get("window") or {}).get("process", "")
        if exe:
            wins = windows_of_exe(exe)
            rep["raintree_open"] = bool(wins)
            if wins:
                rep["maximized"] = any(z for _, z, i in wins if not i)
                try:   # the scaling of the monitor Raintree is actually on (each monitor can differ)
                    h = next((w[0] for w in wins if not w[2]), wins[0][0])
                    dpi = u.GetDpiForWindow(h)
                    if dpi:
                        rep["raintree_scale"] = int(round(dpi * 100 / 96))
                except Exception:
                    pass
    # Update 62: 100% is not required. Autopilot measures in real screen pixels and reads text whatever its size;
    # your laptop runs at 150%. The Scaling choice on the panel says which scaling you use; Autopilot only warns
    # when Raintree's screen isn't at that scaling.
    chosen = str(((recipe or {}).get("settings") or {}).get("display_scaling", "auto")).strip().rstrip("%").lower()
    rep["chosen_scale"] = chosen
    rep["warnings"] += scaling_warnings(rep.get("raintree_scale") or rep["scale"], chosen)
    if rep["raintree_open"] is False:
        rep["warnings"].append("Raintree is not open. Open it to the schedule before starting.")
    elif rep["maximized"] is False:
        rep["warnings"].append("Raintree is not maximized. Autopilot will maximize it when a run starts.")
    return rep


# ---------------------------------------------------------------- reading the Draft Clinical Documents list

DRAFT_DATE_RX = re.compile(r"\b(\d{1,2})[/-](\d{1,2})[/-](\d{2,4})\b")   # 11/16/26 or 11-16-26 (the dashboard uses dashes)


def parse_date(text):
    import datetime
    m = DRAFT_DATE_RX.search(text or "")
    if not m:
        return None
    mo, d, y = int(m.group(1)), int(m.group(2)), int(m.group(3))
    y = y + 2000 if y < 100 else y
    try:
        return datetime.date(y, mo, d)
    except ValueError:
        return None


ALERT_ENTERS, ALERT_ESCS = 5, 2   # update 68 (your rule): every alert: Enter 5 times, then Esc 2 times
ALERT_ROUNDS = 2                  # ...and that whole round at most twice before giving up on it


def alert_key(n):
    """The key for the n-th press (1, 2, ...) on the same alert: Enter x5, then Esc x2, then round again.
    None once ALERT_ROUNDS rounds are used up."""
    per = ALERT_ENTERS + ALERT_ESCS
    if n < 1 or n > per * ALERT_ROUNDS:
        return None
    return "{ENTER}" if (n - 1) % per < ALERT_ENTERS else "{ESC}"


def rows_by_y(words):
    """Words grouped into table rows by how high up they are (a table's columns can come back as separate
    blocks of text, so the reader's own line numbers can't be trusted to keep a row together)."""
    rows = []
    for w in sorted(words, key=lambda w: w["cy"]):
        for r in rows:
            if abs(w["cy"] - r["cy"]) <= 0.6 * max(w["h"], r["h"]):
                r["ws"].append(w)
                r["cy"] = sum(x["cy"] for x in r["ws"]) / len(r["ws"])
                break
        else:
            rows.append({"cy": w["cy"], "h": w["h"], "ws": [w]})
    return [sorted(r["ws"], key=lambda w: w["left"]) for r in rows]


def drafts_from_words(words, x_limit=None):
    """Daily Note rows in the Draft Clinical Documents list: [{first, last, full, date (date object), doc}].
    x_limit keeps only words left of it, so the Signed Off list beside it is not mixed in."""
    keep = [w for w in words if x_limit is None or w["right"] <= x_limit]
    rows = []
    for k, ws in enumerate(rows_by_y(keep)):
        text = " ".join(w["text"] for w in ws)
        d = parse_date(text)
        if d is None or not re.search(r"daily\s*note", text, re.I):
            continue
        one = [dict(w, line=("row", k)) for w in ws]   # the whole row as one line, so the name can be found in it
        got = name_from_words(one, one[0]["cx"], one[0]["cy"], 1)
        if got:
            rows.append({"first": got["first"], "last": got["last"], "full": got["full"], "date": d, "doc": "Daily Note"})
    return rows


def queue_entries(all_rows, picked_rows, letters=1):
    """One queue entry per patient in picked_rows, using enough of the last name to tell them apart from every
    other patient in all_rows who shares the first name: 'Donna Rev' when 'Donna Rand' is also on the list."""
    everyone = sorted({(r["first"], r["last"]) for r in all_rows})
    out, seen = [], {}
    for r in picked_rows:
        key = (r["first"], r["last"])
        if key in seen:
            seen[key]["count"] += 1
            continue
        k = max(1, letters)
        while k < len(r["last"]) and any(f2.lower() == r["first"].lower() and l2.lower() != r["last"].lower()
                                         and l2.lower().startswith(r["last"][:k].lower()) for f2, l2 in everyone):
            k += 1
        item = {"entry": f"{r['first']} {r['last'][:k]}", "full": r["full"], "count": 1, "dates": sorted({r["date"].strftime("%m/%d/%Y")})}
        seen[key] = item
        out.append(item)
    return out


def pick_by_days(rows, days, today=None):
    """days: 0 = today only, N = the last N days, None = every date."""
    import datetime
    today = today or datetime.date.today()
    if days is None:
        return list(rows)
    return [r for r in rows if 0 <= (today - r["date"]).days <= int(days)]


# ---------------------------------------------------------------- finding the text box by its own text

BOX_NOT_BOX = re.compile(r"pain\s+rating|contraindications|questionnaires|medications\s+reviewed|patient.s\s+response|daily\s+assessment|"
                         r"assessment\s+comments|subjective\s+comments|activity\s+comments|total\s+time|foto|\breason\b|diagnosis|"
                         r"note\s+type|date\s*/\s*time", re.I)


def pick_box_rows(words, head, max_below=40, max_width=90):
    """Rows of sentence-like text inside the text box under the heading `head`, nearest first:
    [{x, y, text, tokens}]. x, y is a spot ON the text, so a click there is inside the box and cannot be on the
    pain rating scale, a checkbox or a label. Rows of numbers, labels and short fragments are skipped."""
    h = head["h"]
    out = []
    for ws in rows_by_y(words):
        cy = sum(w["cy"] for w in ws) / len(ws)
        if not (head["cy"] + 1.0 * h < cy < head["cy"] + max_below * h):
            continue
        row = sorted([w for w in ws if head["left"] - 3 * h <= w["left"] <= head["left"] + max_width * h], key=lambda w: w["left"])
        toks = [w for w in row if re.search(r"[A-Za-z]{2,}", w["text"])]
        text = " ".join(w["text"] for w in row)
        if len(toks) < 4 or sum(c.isalpha() for c in text) < 0.55 * len(text.replace(" ", "")) or BOX_NOT_BOX.search(text):
            continue
        w = toks[min(len(toks) - 1, 2)]
        out.append({"x": w["cx"], "y": cy, "text": text, "tokens": [t["text"] for t in toks]})
    return sorted(out, key=lambda r: r["y"])


def text_overlap(copied, tokens):
    """How much of the text seen on screen (tokens) is in the text that was copied, 0..1: proof that the copy came
    from the box that was meant, not from some other field."""
    want = [re.sub(r"[^a-z0-9]", "", t.lower()) for t in tokens if len(re.sub(r"[^A-Za-z0-9]", "", t)) >= 3]
    if not want:
        return 0.0
    hay = re.sub(r"[^a-z0-9 ]", " ", (copied or "").lower())
    have = set(hay.split())
    return sum(1 for t in want if t in have or t in hay) / len(want)


def reword_text(text, patient, cfg):
    safe, tokens = protect(text, patient)
    n = len(safe.split())
    ask = (f"Reword the text below. It has {n} words; your version must have between "
           f"{int(n * 0.85)} and {int(n * 1.15) + 1} words.\n\n{safe}")
    last = []
    for _ in range(cfg.get("attempts", 4)):
        out = clean_model_text(call_model(ask, cfg))
        last = facts_kept(safe, out, tokens)
        if not last and out.strip() != safe.strip():
            return restore(out, tokens)
        got = len(out.split())
        ask = (f"Your last version had {got} words and was rejected ({'; '.join(last) or 'no change'}). "
               f"Reword the text below again. It has {n} words; your version must have between "
               f"{int(n * 0.85)} and {int(n * 1.15) + 1} words. Keep every number, side and negation.\n\n{safe}")
    raise StepError("Rewording kept failing the fact check (" + "; ".join(last) +
                    "). The original text was left unchanged.")


SKIP_TAG_RX = re.compile(r"\[\s*skip\s+([^\]]*)\]", re.I)
DEFAULT_SKIP_OPTIONS = [{"id": "MT", "label": "MT (Manual therapy code)", "match": r"manual\s*ther|\bMT\b|97140"}]


def split_skip(entry):
    """'Donna R (2) [skip MT+Ice]' -> ('Donna R (2)', ['MT', 'ICE']). The tag has no commas, so it
    can sit inside the comma-separated queue."""
    m = SKIP_TAG_RX.search(entry)
    if not m:
        return entry.strip(), []
    ids = [t.upper() for t in re.split(r"[+/&\s]+", m.group(1)) if t.strip()]
    return (entry[:m.start()] + " " + entry[m.end():]).strip(), ids


def parse_queue(raw, with_workflow=False, with_skips=False):
    """'Donna R, Deborah R (2) [skip MT]' or one per line -> ([('Donna','R'), ...], [bad entries]).
    '(2)' after a name means workflow 2 (note + charges); otherwise workflow 1.
    With with_workflow=True the patients come back as (first, last, workflow); with_skips=True adds a
    fourth item, the list of skip-option ids for that patient."""
    raw = "\n".join(ln for ln in (raw or "").splitlines() if not ln.strip().startswith("#"))  # a comment may hold commas
    entries = [e.strip() for e in re.split(r"[,;\n]+", raw) if e.strip()]
    patients, bad = [], []
    for e in entries:
        e, skip = split_skip(e)
        wf = 1
        m = re.search(r"\(\s*([12])\s*\)\s*$", e)
        if m:
            wf, e = int(m.group(1)), e[:m.start()].strip()
        parts = e.replace(".", " ").split()
        if len(parts) >= 2 and re.fullmatch(r"[A-Za-z][A-Za-z'-]*", parts[-1]):
            cap = lambda w: re.sub(r"[A-Za-z]+", lambda m: m.group(0).capitalize(), w)
            pt = (" ".join(cap(p) for p in parts[:-1]), cap(parts[-1]))
            patients.append(pt + (wf, skip) if with_skips else pt + (wf,) if with_workflow else pt)
        else:
            bad.append(e)
    return patients, bad


def parse_patient(text):
    """'John D', 'John D.' or 'John Doe' -> ('John', 'D' / 'Doe')."""
    found, bad = parse_queue(text)
    if len(found) != 1 or bad:
        sys.exit('Enter the patient as first name and the start of the last name, '
                 'for example "John D" or "John Doe".')
    return found[0]


def fuzzy_name_hits(words, first, last):
    """Find 'First Last...' or 'Last..., First' when the reader misread a letter or two of the
    first name (the first letter must match). The last-name start must match exactly."""
    from difflib import SequenceMatcher
    f, l = _norm(first), _norm(last)
    hits = []
    for ws in screen_lines(words):
        toks = [(w, _norm(w["text"])) for w in ws]
        for i in range(len(toks) - 1):
            (w1, a), (w2, b) = toks[i], toks[i + 1]
            ok1 = a and a[0] == f[0] and SequenceMatcher(None, a, f).ratio() >= 0.8 and b.startswith(l)
            ok2 = b and b[0] == f[0] and SequenceMatcher(None, b, f).ratio() >= 0.8 and a.startswith(l)
            if ok1 or ok2:
                hits.append(box_of([w1, w2]))
    return hits


def line_names(text, full, cutoff=0.75):
    """Does this line name the patient 'First Last' (or 'Last, First'), allowing a misread letter or two?
    The first letter of each name must match."""
    from difflib import SequenceMatcher
    words = full.split()
    if len(words) < 2:
        return False
    f, l = _norm(" ".join(words[:-1])), _norm(words[-1])
    toks = [_norm(w) for w in re.split(r"[\s,]+", text) if _norm(w)]

    def like(a, b):
        return a[:1] == b[:1] and SequenceMatcher(None, a, b).ratio() >= cutoff

    for a, b in zip(toks, toks[1:]):
        if (like(a, f) and like(b, l)) or (like(a, l) and like(b, f)):
            return True
    return False


def full_name_regex(full):
    """'Donna Revis' -> matches 'Donna Revis' or 'Revis, Donna' exactly (any case)."""
    words = full.split()
    first, last = " ".join(words[:-1]), words[-1]
    f, l = r"\s+".join(map(re.escape, first.split())), re.escape(last)
    return re.compile(rf"(?i)(?<![\w'-]){f}\s+{l}(?![\w'-])|(?<![\w'-]){l}\s*,\s*{f}(?![\w'-])")


def name_key(text):
    """'Revis, Donna' and 'Donna Revis' -> 'Donna Revis'."""
    t = " ".join(text.replace(",", " , ").split())
    if "," in t:
        last, first = [x.strip() for x in t.split(",", 1)]
        t = f"{first} {last}"
    words = [w.strip(",.") for w in t.split() if w.strip(",.")]
    return " ".join(w.capitalize() for w in words)


def suggest_prefixes(first, names):
    """Shortest last-name start that tells each full name apart, e.g. Donna Rev / Donna Rob."""
    lasts = [n.split()[-1] for n in names]
    out = []
    for last in lasts:
        k = 1
        while k < len(last) and sum(x.lower().startswith(last[:k].lower()) for x in lasts) > 1:
            k += 1
        out.append(f"{first} {last[:k]}")
    return out


def patient_regex(first, initial):
    """Matches 'John D...' and 'D..., John' (any case)."""
    f, i = re.escape(first), re.escape(initial)
    return re.compile(rf"(?i)((?<![\w'-]){f}\b\s+{i})|((?<![\w'-]){i}[\w'-]*\s*,\s*{f}\b)")


def ocr_matches(data, rx, scale=1.0):
    """Find the patient in pytesseract image_to_data output. Returns centers."""
    lines = {}
    for k, word in enumerate(data["text"]):
        if word and word.strip():
            key = (data["block_num"][k], data["par_num"][k], data["line_num"][k])
            lines.setdefault(key, []).append(k)
    hits = []
    for idx in lines.values():
        for a, b in zip(idx, idx[1:]):
            pair = f"{data['text'][a]} {data['text'][b]}"
            if rx.search(pair):
                left = data["left"][a]
                right = data["left"][b] + data["width"][b]
                top = min(data["top"][a], data["top"][b])
                h = max(data["height"][a], data["height"][b])
                hits.append((int((left + right) / 2 / scale), int((top + h / 2) / scale)))
    return hits


# ---------------------------------------------------------------- engine

SKIP_WINDOWS = re.compile(r"(?i)(autopilot|^program manager$|^settings$|^task manager$|^microsoft text input)")


SKIP_EXES = {"chrome.exe", "msedge.exe", "firefox.exe", "brave.exe", "opera.exe", "iexplore.exe",
             "explorer.exe", "cmd.exe", "conhost.exe", "windowsterminal.exe", "powershell.exe",
             "python.exe", "pythonw.exe", "py.exe", "outlook.exe", "teams.exe", "ms-teams.exe"}


def exe_of(wrapper):
    """Program file name for a window, e.g. 'Raintree.exe'. '' if unknown."""
    try:
        from pywinauto.application import process_module
        return re.split(r"[\\/]", process_module(wrapper.process_id()))[-1]
    except Exception:
        return ""


def app_windows(backend):
    """Visible top-level windows other than Autopilot's own."""
    from pywinauto import Desktop
    out = []
    for w in Desktop(backend=backend).windows():
        try:
            title = (w.window_text() or "").strip()
            if not title or not w.is_visible() or SKIP_WINDOWS.search(title):
                continue
            exe = exe_of(w)
            if exe.lower() in SKIP_EXES:
                continue
            out.append({"title": title, "exe": exe, "handle": w.handle})
        except Exception:
            continue
    return out


def foreground_handle():
    try:
        import ctypes
        return ctypes.windll.user32.GetForegroundWindow()
    except Exception:
        return None


def _bitmap_attempts(img):
    """Different ways of handing a screenshot to Windows. Yields (label, coroutine-maker)."""
    from winrt.windows.graphics.imaging import (SoftwareBitmap, BitmapPixelFormat,
                                                BitmapAlphaMode, BitmapDecoder)
    from winrt.windows.storage.streams import DataWriter, InMemoryRandomAccessStream
    rgba = img.convert("RGBA")

    async def from_raw_4():
        w = DataWriter()
        w.write_bytes(rgba.tobytes("raw", "BGRA"))
        return SoftwareBitmap.create_copy_from_buffer(
            w.detach_buffer(), BitmapPixelFormat.BGRA8, rgba.width, rgba.height)

    async def from_png_stream():
        import io
        png = io.BytesIO()
        rgba.save(png, format="PNG")
        stream = InMemoryRandomAccessStream()
        w = DataWriter(stream)
        w.write_bytes(png.getvalue())
        await w.store_async()
        w.detach_stream()
        stream.seek(0)
        decoder = await BitmapDecoder.create_async(stream)
        bmp = await decoder.get_software_bitmap_async()
        return SoftwareBitmap.convert(bmp, BitmapPixelFormat.BGRA8, BitmapAlphaMode.PREMULTIPLIED)

    async def from_temp_file():
        import os
        import tempfile
        from winrt.windows.storage import StorageFile, FileAccessMode
        fd, path = tempfile.mkstemp(suffix=".png")
        os.close(fd)
        try:
            rgba.save(path, format="PNG")
            f = await StorageFile.get_file_from_path_async(path)
            stream = await f.open_async(FileAccessMode.READ)
            decoder = await BitmapDecoder.create_async(stream)
            bmp = await decoder.get_software_bitmap_async()
            stream.close()
            return SoftwareBitmap.convert(bmp, BitmapPixelFormat.BGRA8, BitmapAlphaMode.PREMULTIPLIED)
        finally:
            try:
                os.remove(path)  # the screenshot may show patient data
            except Exception:
                pass

    return [("raw", from_raw_4), ("png stream", from_png_stream), ("temp file", from_temp_file)]


_OCR_METHOD = {}


def windows_ocr_words(img):
    """Read text with the OCR built into Windows 10/11 (no install needed).
    Returns the same dict layout as pytesseract.image_to_data, or None if unavailable."""
    try:
        import asyncio
        from winrt.windows.media.ocr import OcrEngine
    except Exception:
        return None
    engine = OcrEngine.try_create_from_user_profile_languages()
    if engine is None:
        return None
    attempts = _bitmap_attempts(img)
    if "ok" in _OCR_METHOD:  # reuse whichever way worked last time
        attempts.sort(key=lambda a: a[0] != _OCR_METHOD["ok"])

    async def run(make):
        bmp = await make()
        return await engine.recognize_async(bmp)

    errors = []
    result = None
    for label, make in attempts:
        try:
            result = asyncio.run(run(make))
            _OCR_METHOD["ok"] = label
            break
        except Exception as e:
            errors.append(f"{label}: {e}")
    if result is None:
        raise RuntimeError("; ".join(errors))

    data = {k: [] for k in ("text", "left", "top", "width", "height", "block_num", "par_num", "line_num")}
    for ln, line in enumerate(result.lines, 1):
        for word in line.words:
            r = word.bounding_rect
            data["text"].append(word.text)
            data["left"].append(int(r.x))
            data["top"].append(int(r.y))
            data["width"].append(int(r.width))
            data["height"].append(int(r.height))
            data["block_num"].append(1)
            data["par_num"].append(1)
            data["line_num"].append(ln)
    return data


def ocr_selftest(recipe=None):
    """Read the current screen and report only counts (no screen text is printed). Passes if the Windows text
    reader works, or failing that if Tesseract does (real runs fall back to it)."""
    import pyautogui
    img = grab()
    img = img.resize((img.width * 2, img.height * 2)) if img.width < 2000 else img
    problem = ""
    try:
        data = windows_ocr_words(img)
    except Exception as e:
        data = None
        problem = f"The Windows text reader did not work: {e}"
    if data is not None:
        n = sum(1 for t in data["text"] if t.strip())
        say(f"  Text reader is working ({_OCR_METHOD.get('ok')} method). It read {n} words on screen.")
        return 0
    problem = problem or "The Windows text reader is not available on this laptop."
    try:
        import pytesseract
        cmd = (recipe or {}).get("settings", {}).get("tesseract_cmd")
        if cmd:
            pytesseract.pytesseract.tesseract_cmd = cmd
        words = pytesseract.image_to_data(img, output_type=pytesseract.Output.DICT)["text"]
        say(f"  {problem} Autopilot will use Tesseract instead (Tesseract read {sum(1 for t in words if t.strip())} words on screen).")
        return 0
    except Exception as e:
        say(f"  {problem} Tesseract did not work either: {str(e)[:200]}")
        say("  Send this message to Claude.")
        return 1


def read_screen_words(img, recipe):
    """Words on a screenshot with positions. Tries Windows OCR, then Tesseract."""
    errors = []
    try:
        data = windows_ocr_words(img)
        if data is not None:
            return data
        errors.append("Windows text reader not available")
    except Exception as e:
        errors.append(f"Windows text reader: {e}")
    try:
        import pytesseract
        cmd = recipe.get("settings", {}).get("tesseract_cmd")
        if cmd:
            pytesseract.pytesseract.tesseract_cmd = cmd
        return pytesseract.image_to_data(img, output_type=pytesseract.Output.DICT)
    except Exception as e:
        errors.append(f"Tesseract: {e}")
    raise StepError("Could not read text on the screen (" + "; ".join(errors) + "). "
                    "Run 'Update add-ons' in the Autopilot folder.")


def box_of(words):
    l = min(w["left"] for w in words); t = min(w["top"] for w in words)
    r = max(w["right"] for w in words); b = max(w["bottom"] for w in words)
    h = max(w["h"] for w in words)
    return {"left": l, "top": t, "right": r, "bottom": b, "cx": (l + r) / 2, "cy": (t + b) / 2,
            "h": h, "text": " ".join(w["text"] for w in sorted(words, key=lambda w: w["left"]))}


# Words that sit next to names on a schedule but are not names ("Daily Note", "Initial Evaluation" ...)
CUE_STOP = {"daily", "note", "notes", "evaluation", "eval", "visit", "therapy", "physical", "occupational",
            "initial", "follow", "followup", "progress", "report", "reeval", "re-eval", "cancelled", "canceled",
            "no", "show", "new", "patient", "treatment", "discharge", "summary", "appointment", "speech",
            "dashboard", "schedule", "sign", "draft", "clinical", "documents", "signed", "off", "status"}


def name_from_words(words, px, py, letters=1):
    """The patient name on the row of text at screen point (px, py), from words read off the screen.
    Rows are formed by how high up the words are, not by the reader's own line numbers: a wide table row can come
    back from the reader as several separate pieces. Handles 'Last, First' and 'First Last'.
    Returns {first, last, entry, full, style} or None. entry is 'First L' (letters = how much of the last name to keep)."""
    best = None
    for ws in rows_by_y(words):
        cy = sum(w["cy"] for w in ws) / len(ws)
        h = max(w["h"] for w in ws)
        d = abs(cy - py)
        if d <= max(h * 0.9, 8) and (best is None or d < best[0]):
            best = (d, ws)
    if not best:
        return None
    text, spans = "", []
    for w in best[1]:
        if text:
            text += " "
        spans.append((len(text), len(text) + len(w["text"]), w))
        text += w["text"]

    def x_range(m):
        sel = [w for a, b, w in spans if a < m.end() and b > m.start()]
        return (min(w["left"] for w in sel), max(w["right"] for w in sel)) if sel else (0, 0)

    def gap(rng):
        return 0 if rng[0] <= px <= rng[1] else min(abs(px - rng[0]), abs(px - rng[1]))

    name = r"[A-Z][A-Za-z'\u2019-]{1,}"
    cands = []
    for m in re.finditer(rf"(?<![\w'\u2019-])({name})\s*,\s*({name})(?![\w'\u2019-])", text):
        last, first = m.group(1), m.group(2)
        if first.lower() not in CUE_STOP and last.lower() not in CUE_STOP:
            cands.append((gap(x_range(m)), first, last, "Last, First"))
    if not cands:
        mixed = r"[A-Z][a-z][A-Za-z'\u2019-]*"
        for m in re.finditer(rf"(?<![\w'\u2019-])({mixed})\s+({mixed})(?![\w'\u2019-])", text):
            first, last = m.group(1), m.group(2)
            if first.lower() not in CUE_STOP and last.lower() not in CUE_STOP:
                cands.append((gap(x_range(m)), first, last, "First Last"))
    if not cands:
        return None
    _, first, last, style = min(cands, key=lambda c: c[0])
    cap = lambda t: re.sub(r"[A-Za-z]+", lambda m: m.group(0).capitalize(), t)
    first, last = cap(first), cap(last)
    row = best[1]
    return {"first": first, "last": last, "entry": f"{first} {last[:max(1, letters)]}", "full": f"{first} {last}", "style": style,
            "row_box": (min(w["left"] for w in row), min(w["top"] for w in row), max(w["right"] for w in row), max(w["bottom"] for w in row))}


def screen_width():
    """Width of all screens together, in pixels (what a full-width screenshot covers)."""
    if sys.platform == "win32":
        try:
            import ctypes
            w = ctypes.windll.user32.GetSystemMetrics(78)  # SM_CXVIRTUALSCREEN
            if w > 0:
                return int(w)
        except Exception:
            pass
    return 1920


def virtual_screen():
    """(left, top, width, height) of all monitors together. Left/top are negative when a monitor sits left of / above the main one."""
    if sys.platform == "win32":
        try:
            import ctypes
            u = ctypes.windll.user32
            w, h = u.GetSystemMetrics(78), u.GetSystemMetrics(79)
            if w > 0 and h > 0:
                return (u.GetSystemMetrics(76), u.GetSystemMetrics(77), w, h)
        except Exception:
            pass
    return (0, 0, screen_width(), 1080)


def window_rect_at(x, y):
    """(left, top, right, bottom) of the top-level window under screen point (x, y), or None. Real pixels (this program is DPI-aware)."""
    if sys.platform != "win32":
        return None
    try:
        import ctypes
        from ctypes import wintypes
        u = ctypes.windll.user32

        class POINT(ctypes.Structure):
            _fields_ = [("x", ctypes.c_long), ("y", ctypes.c_long)]

        u.WindowFromPhysicalPoint.argtypes = [POINT]
        u.WindowFromPhysicalPoint.restype = wintypes.HWND
        u.GetAncestor.argtypes = [wintypes.HWND, wintypes.UINT]
        u.GetAncestor.restype = wintypes.HWND
        h = u.WindowFromPhysicalPoint(POINT(int(x), int(y)))
        if not h:
            return None
        root = u.GetAncestor(h, 2) or h
        r = wintypes.RECT()
        if not u.GetWindowRect(root, ctypes.byref(r)):
            return None
        return (r.left, r.top, r.right, r.bottom)
    except Exception:
        return None


def rects_of_pid(pid):
    """Rectangles of the visible top-level windows of one process (the Autopilot window, its banner and dialogs),
    so text that belongs to Autopilot itself is never mistaken for a patient name."""
    if sys.platform != "win32" or not pid:
        return []
    try:
        import ctypes
        from ctypes import wintypes
        u = ctypes.windll.user32
        out = []
        proc = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

        def cb(h, _):
            if u.IsWindowVisible(h):
                p = wintypes.DWORD()
                u.GetWindowThreadProcessId(h, ctypes.byref(p))
                if p.value == int(pid):
                    r = wintypes.RECT()
                    u.GetWindowRect(h, ctypes.byref(r))
                    out.append((r.left, r.top, r.right, r.bottom))
            return True

        u.EnumWindows(proc(cb), 0)
        return out
    except Exception:
        return []


def capture_band(x, y, recipe):
    """Take the picture NOW: a thin band of the screen at the pointer's height, as wide as the window under the
    pointer (not the other monitors). Everything slow (reading it) happens afterwards, from this picture."""
    cfg = recipe.get("settings", {}).get("cue", {})
    bh = int(cfg.get("band_height", 90))
    vx, vy, vw, vh = virtual_screen()
    rect = window_rect_at(x, y)
    left, right = (max(rect[0], vx), min(rect[2], vx + vw)) if rect else (vx, vx + vw)
    if cfg.get("band_width"):
        left, right = int(x - int(cfg["band_width"]) / 2), int(x + int(cfg["band_width"]) / 2)
    elif right - left < 300:  # a small window: use the whole width of the screen it is on
        left, right = vx, vx + vw
    top = int(min(max(vy, y - bh / 2), vy + vh - bh))
    region = (int(left), top, int(right - left), bh)
    return {"img": grab(region), "region": region, "x": x, "y": y}


def ocr_band(cap, recipe, ignore_rects=(), debug_path=None):
    """Read the picture from capture_band and find the patient name at the click. Returns a dict with ok True/False.
    Words inside ignore_rects (Autopilot's own windows) are dropped. debug_path: save a picture marking where the
    click was (red cross) and which row was read (green box), so a wrong name can be seen at a glance."""
    cfg = recipe.get("settings", {}).get("cue", {})
    img, region, x, y = cap["img"], cap["region"], cap["x"], cap["y"]
    orig = img
    scale = 2.0 if max(img.width, img.height) * 2 <= 3900 else 1.0
    if scale != 1.0:
        img = img.resize((int(img.width * scale), int(img.height * scale)))
    data = read_screen_words(img, recipe)
    words, dropped = [], 0
    for k, t in enumerate(data["text"]):
        if not t or not t.strip():
            continue
        l = region[0] + data["left"][k] / scale
        tp = region[1] + data["top"][k] / scale
        w = data["width"][k] / scale
        h = max(1.0, data["height"][k] / scale)
        cx, cy = l + w / 2, tp + h / 2
        if any(r[0] <= cx <= r[2] and r[1] <= cy <= r[3] for r in ignore_rects):
            dropped += 1
            continue
        words.append({"text": t.strip(), "left": l, "top": tp, "right": l + w, "bottom": tp + h, "cx": cx, "cy": cy, "h": h,
                      "line": (data["block_num"][k], data["par_num"][k], data["line_num"][k])})
    got = name_from_words(words, x, y, int(cfg.get("letters", 1)))
    seen = {"words": len(words), "rows": len(rows_by_y(words)), "ignored": dropped}   # counts only, no text
    if debug_path:
        try:
            from PIL import ImageDraw
            im = orig.convert("RGB").resize(img.size)
            d = ImageDraw.Draw(im)
            px, py = (x - region[0]) * scale, (y - region[1]) * scale
            d.line([(px - 30, py), (px + 30, py)], fill=(255, 0, 0), width=3)
            d.line([(px, py - 30), (px, py + 30)], fill=(255, 0, 0), width=3)
            if got and got.get("row_box"):
                l, tp, r, b = got["row_box"]
                d.rectangle([(l - region[0]) * scale - 4, (tp - region[1]) * scale - 4, (r - region[0]) * scale + 4, (b - region[1]) * scale + 4],
                            outline=(0, 190, 0), width=3)
            im.save(debug_path)
            seen["capture"] = str(debug_path)
        except Exception:
            pass
    if not got:
        return {"ok": False, "reason": "no_name", **seen}
    return {"ok": True, **got, **seen}


def read_name_at(x, y, recipe):
    """Read the patient name at screen point (x, y), taking the picture right now (one-shot version)."""
    return ocr_band(capture_band(x, y, recipe), recipe)


def cue_server(recipe_path, ignore_pid=None):
    """A helper that stays running so the picture is taken the instant a middle-click arrives, not after a new
    program has started up. Reads one JSON request per line on stdin ({id, x, y, debug}), takes the picture at once,
    and writes one JSON answer per line ({id, ok, ...}) as soon as the picture has been read."""
    import queue as _queue
    recipe = read_recipe(recipe_path)
    jobs, out_lock = _queue.Queue(), threading.Lock()

    def emit(obj):
        with out_lock:
            sys.stdout.write(json.dumps(obj) + "\n")
            sys.stdout.flush()

    def worker():
        while True:
            job = jobs.get()
            if job is None:
                return
            try:
                res = ocr_band(job["cap"], recipe, job["ignore"], job.get("debug"))
            except Exception as e:  # reported as data, never logged (it could hold a patient name)
                res = {"ok": False, "reason": "error", "detail": str(e)[:200]}
            emit({"id": job["id"], **res})

    threading.Thread(target=worker, daemon=True).start()
    emit({"ready": True})
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
        except ValueError:
            continue
        if req.get("quit"):
            break
        try:
            cap = capture_band(req["x"], req["y"], recipe)          # the picture is taken NOW
            jobs.put({"id": req.get("id"), "cap": cap, "ignore": rects_of_pid(ignore_pid), "debug": req.get("debug")})
        except Exception as e:
            emit({"id": req.get("id"), "ok": False, "reason": "error", "detail": str(e)[:200]})
    jobs.put(None)


def screen_lines(words):
    lines = {}
    for w in words:
        lines.setdefault(w["line"], []).append(w)
    out = []
    for ws in lines.values():
        ws.sort(key=lambda w: w["left"])
        out.append(ws)
    return out


def find_phrases(words, pattern):
    """Boxes of every place a phrase (regex, any case) appears on screen."""
    rx = re.compile(pattern, re.I) if isinstance(pattern, str) else pattern
    hits = []
    for ws in screen_lines(words):
        text, spans = "", []
        for w in ws:
            if text:
                text += " "
            spans.append((len(text), len(text) + len(w["text"]), w))
            text += w["text"]
        for m in rx.finditer(text):
            sel = [w for a, b, w in spans if a < m.end() and b > m.start()]
            if sel:
                hits.append(box_of(sel))
    return hits


def _norm(t):
    return re.sub(r"[^a-z0-9]", "", t.lower())


LOOKALIKE = [{"s", "5"}, {"o", "0"}, {"l", "1"}, {"i", "l"}, {"i", "1"}, {"b", "8"}, {"g", "9"}, {"z", "2"}]


def fuzzy_phrases(words, phrase, cutoff=0.8):
    """Like find_phrases, but tolerates small misreadings ('Subiective', 'Sub jective').
    The first letter must match (or be a look-alike), so 'Objective' never passes for 'Subjective'."""
    from difflib import SequenceMatcher
    toks = [_norm(t) for t in phrase.split() if _norm(t)]

    def sim(a, b):
        if not a or not b or not (a[0] == b[0] or {a[0], b[0]} in LOOKALIKE):
            return 0.0
        return SequenceMatcher(None, a, b).ratio()
    hits = []
    for ws in screen_lines(words):
        i = 0
        while i < len(ws):
            j, used = i, []
            for tok in toks:
                if j >= len(ws):
                    break
                one = _norm(ws[j]["text"])
                two = one + _norm(ws[j + 1]["text"]) if j + 1 < len(ws) else ""
                if two and sim(two, tok) > sim(one, tok) and sim(two, tok) >= cutoff:
                    used += [ws[j], ws[j + 1]]
                    j += 2
                elif sim(one, tok) >= cutoff:
                    used.append(ws[j])
                    j += 1
                else:
                    used = None
                    break
            if used and len(used) >= len(toks):
                hits.append(box_of(used))
            i += 1
    return hits


def nearest(hits, anchors):
    return min(hits, key=lambda h: min((h["cx"] - a["cx"]) ** 2 + (h["cy"] - a["cy"]) ** 2 for a in anchors))


NOT_POPUPS = {"tooltips_class32", "THintWindow", "TPUtilWindow", "IME", "MSCTFIME UI", "ComboLBox",
              "TApplication", "Shell_TrayWnd", "Progman", "WorkerW"}


def process_windows(pid):
    """Visible, non-minimized top-level windows of a process: [(hwnd, class, (l, t, r, b))]."""
    if sys.platform != "win32":
        return []
    import ctypes
    from ctypes import wintypes
    user32 = ctypes.windll.user32
    out = []
    proc = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

    def cb(h, _):
        if not user32.IsWindowVisible(h) or user32.IsIconic(h):
            return True
        p = wintypes.DWORD()
        user32.GetWindowThreadProcessId(h, ctypes.byref(p))
        if p.value != pid:
            return True
        buf = ctypes.create_unicode_buffer(256)
        user32.GetClassNameW(h, buf, 256)
        r = wintypes.RECT()
        user32.GetWindowRect(h, ctypes.byref(r))
        out.append((int(h), buf.value, (r.left, r.top, r.right, r.bottom)))
        return True

    user32.EnumWindows(proc(cb), 0)
    return out


def window_pid(hwnd):
    if sys.platform != "win32" or not hwnd:
        return None
    import ctypes
    from ctypes import wintypes
    p = wintypes.DWORD()
    ctypes.windll.user32.GetWindowThreadProcessId(hwnd, ctypes.byref(p))
    return p.value


# ---------------------------------------------------------------- Autopilot's own windows (update 50)
# The Autopilot bar, its panel and the "AUTOPILOT RUNNING" banner sit on top of Raintree. Autopilot must never
# read its own words as if they were Raintree's (its status line says things like "Foto not required" and
# "Reason: Patient not appropriate..."), never judge a checkbox from its own dark background, and never click
# or type into itself. The window asks Windows to leave it out of screen pictures while a patient runs and
# writes ui_windows.json saying which windows that worked for; anything of Autopilot's still showing is masked.

UI_STATE_FILE = Path(__file__).resolve().parent / "ui_windows.json"
_UI_CACHE = {"mtime": None, "data": {}}


def ui_state():
    """What the Autopilot window last wrote: {'pid': int, 'excluded': [hwnd, ...]} (empty if nothing)."""
    try:
        m = UI_STATE_FILE.stat().st_mtime
    except OSError:
        return {}
    if _UI_CACHE["mtime"] != m:
        try:
            _UI_CACHE["data"] = json.loads(UI_STATE_FILE.read_text(encoding="utf-8")) or {}
        except Exception:
            _UI_CACHE["data"] = {}
        _UI_CACHE["mtime"] = m
    return _UI_CACHE["data"]


def autopilot_pids():
    """Process ids whose windows are Autopilot's: this worker, the window that started it."""
    pids = {os.getpid()}
    try:
        pid = int(ui_state().get("pid") or 0)
    except Exception:
        pid = 0
    if not pid:  # the window hasn't said yet: it is the program that started this worker
        try:
            pid = os.getppid()
        except Exception:
            pid = 0
    if pid:
        pids.add(pid)
    return pids


def _excluded_from_capture(h, listed):
    if h in listed:
        return True
    if sys.platform != "win32":
        return False
    try:
        import ctypes
        from ctypes import wintypes
        aff = wintypes.DWORD(0)
        if ctypes.windll.user32.GetWindowDisplayAffinity(wintypes.HWND(h), ctypes.byref(aff)):
            return aff.value == 0x11  # WDA_EXCLUDEFROMCAPTURE: screen pictures show Raintree underneath
    except Exception:
        pass
    return False


def autopilot_windows():
    """Visible windows of Autopilot itself: [(hwnd, (l, t, r, b), excluded_from_capture)]."""
    if sys.platform != "win32":
        return []
    listed = set()
    try:
        listed = {int(h) for h in ui_state().get("excluded", [])}
    except Exception:
        pass
    out = []
    for pid in autopilot_pids():
        for h, _cls, rect in process_windows(pid):
            if (rect[2] - rect[0]) < 4 or (rect[3] - rect[1]) < 4:
                continue
            out.append((h, rect, _excluded_from_capture(h, listed)))
    return out


def autopilot_cover_rects():
    """Rectangles where screen pictures show Autopilot instead of Raintree (none while it is hidden from capture)."""
    try:
        return [r for _h, r, excluded in autopilot_windows() if not excluded]
    except Exception:
        return []


def in_rects(x, y, rects, pad=0):
    return any(l - pad <= x <= r + pad and t - pad <= y <= b + pad for l, t, r, b in rects)


def overlaps_rects(box, rects):
    l, t, r, b = box
    return any(l < R and r > L and t < B and b > T for L, T, R, B in rects)


def drop_covered_words(words, rects):
    """Words whose middle sits on an Autopilot window are Autopilot's own words, not Raintree's."""
    if not rects:
        return words
    return [w for w in words if not in_rects(w["cx"], w["cy"], rects)]


def autopilot_window_at(x, y):
    """The top-level Autopilot window under a screen point, or None."""
    if sys.platform != "win32":
        return None
    try:
        import ctypes
        from ctypes import wintypes
        u = ctypes.windll.user32
        h = u.WindowFromPoint(wintypes.POINT(int(x), int(y)))
        if not h:
            return None
        root = u.GetAncestor(h, 2) or h  # GA_ROOT
        return int(root) if window_pid(root) in autopilot_pids() else None
    except Exception:
        return None


@contextlib.contextmanager
def pass_through(x, y):
    """Let one click or wheel turn at (x, y) go through an Autopilot window to Raintree underneath."""
    h = autopilot_window_at(x, y) if x is not None and y is not None else None
    if not h:
        yield
        return
    import ctypes
    u = ctypes.windll.user32
    ex = u.GetWindowLongW(h, -20)
    if ex & 0x80000:  # already layered: just make it click-through for a moment
        u.SetWindowLongW(h, -20, ex | 0x20)
        restore = lambda: u.SetWindowLongW(h, -20, ex)
    else:  # not layered: hide it for a moment instead (SW_HIDE, then SW_SHOWNA so it never takes the focus)
        u.ShowWindow(h, 0)
        restore = lambda: u.ShowWindow(h, 8)
    log.info("a click went through the Autopilot window to Raintree")
    try:
        yield
    finally:
        time.sleep(0.2)  # Windows routes the click a moment after it is sent
        try:
            restore()
        except Exception:
            pass


def _xy_of(args, kw):
    x, y = kw.get("x"), kw.get("y")
    if x is None and args:
        a = args[0]
        if isinstance(a, (tuple, list)) and len(a) >= 2:
            x, y = a[0], a[1]
        elif isinstance(a, (int, float)) and len(args) > 1 and isinstance(args[1], (int, float)):
            x, y = a, args[1]
    return x, y


class GuardedMouse:
    """pyautogui, except that a click or wheel turn on top of an Autopilot window goes through it to Raintree,
    and keys are only ever typed into Raintree (never into the Autopilot bar if it happens to have the focus)."""
    POINTED = {"click", "doubleClick", "tripleClick", "rightClick", "middleClick", "mouseDown", "mouseUp", "dragTo"}
    WHEEL = {"scroll", "hscroll", "vscroll"}
    KEYS = {"press", "hotkey", "keyDown", "write", "typewrite"}

    def __init__(self, pg, refocus=None):
        object.__setattr__(self, "_pg", pg)
        object.__setattr__(self, "_refocus", refocus or (lambda: None))

    def __getattr__(self, name):
        attr = getattr(self._pg, name)
        if not callable(attr) or name not in (self.POINTED | self.WHEEL | self.KEYS):
            return attr
        pg, refocus = self._pg, self._refocus

        def call(*args, **kw):
            if name in self.KEYS:
                refocus()
                return attr(*args, **kw)
            x, y = (_xy_of(args[1:], kw) if name in self.WHEEL else _xy_of(args, kw))
            if x is None:
                try:
                    x, y = pg.position()
                except Exception:
                    x = y = None
            with pass_through(x, y):
                return attr(*args, **kw)
        return call

    def __setattr__(self, name, value):
        setattr(self._pg, name, value)


def guard_send_keys(refocus):
    """Make pywinauto's send_keys put Raintree in front first if an Autopilot window has the focus."""
    try:
        import pywinauto.keyboard as kb
    except Exception:
        return
    plain = getattr(kb, "_autopilot_plain_send_keys", None) or kb.send_keys
    kb._autopilot_plain_send_keys = plain

    def send_keys(*args, **kw):
        refocus()
        return plain(*args, **kw)
    kb.send_keys = send_keys


def top_windows():
    """Every visible titled top-level window, read straight from Windows (never waits on a busy program):
    [(hwnd, title, exe, pid, area)]."""
    if sys.platform != "win32":
        return []
    import ctypes
    from ctypes import wintypes
    user32, kernel32 = ctypes.windll.user32, ctypes.windll.kernel32
    out = []
    proc = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

    def cb(h, _):
        if not user32.IsWindowVisible(h):
            return True
        r = wintypes.RECT()
        user32.GetWindowRect(h, ctypes.byref(r))
        if (r.right - r.left) < 200 or (r.bottom - r.top) < 150:  # tiny helper windows
            return True
        n = user32.GetWindowTextLengthW(h)
        if n <= 0:
            return True
        buf = ctypes.create_unicode_buffer(n + 1)
        user32.GetWindowTextW(h, buf, n + 1)
        pid = wintypes.DWORD()
        user32.GetWindowThreadProcessId(h, ctypes.byref(pid))
        exe = ""
        hp = kernel32.OpenProcess(0x1000, False, pid.value)
        if hp:
            size = wintypes.DWORD(520)
            pbuf = ctypes.create_unicode_buffer(520)
            if kernel32.QueryFullProcessImageNameW(hp, 0, pbuf, ctypes.byref(size)):
                exe = re.split(r"[\\/]", pbuf.value)[-1]
            kernel32.CloseHandle(hp)
        out.append((int(h), buf.value.strip(), exe, pid.value, (r.right - r.left) * (r.bottom - r.top)))
        return True

    user32.EnumWindows(proc(cb), 0)
    return out


def raintree_candidates(title_re, exe=""):
    """Raintree's main window(s) by remembered program file, else by title; never Autopilot or a browser."""
    rx = re.compile(title_re or "raintree", re.I)
    mine = autopilot_pids()
    out = []
    for h, title, x, pid, area in top_windows():
        if pid in mine or not title or SKIP_WINDOWS.search(title) or x.lower() in SKIP_EXES:
            continue
        if exe:
            if x.lower() == exe.lower():
                out.append((h, title, x, area))
        elif rx.search(title):
            out.append((h, title, x, area))
    if exe and len(out) > 1:  # several windows of Raintree's program: prefer the one with the expected title
        titled = [c for c in out if rx.search(c[1])]
        out = titled or out
    out.sort(key=lambda c: -c[3])  # the biggest first: the main window, not a message over it
    return [c[:3] for c in out]


class Engine:
    def __init__(self, recipe, note, mode, patient=None):
        self.recipe = recipe
        self.note = note
        self.mode = mode
        self.patient = patient
        self.full_name = None
        self.edited = False
        self.save_retried = False
        self.warnings = []
        self.skip_ids, self.skip_rx, self.skip_seen = [], None, set()
        self.charges_verified, self.sim_store, self.pause_file, self.emit = False, None, None, None
        self.audit_steps, self.charges_text = [], None
        self.win = None
        self.base_dir = Path(recipe.get("_dir", "."))
        import pyautogui
        pyautogui.FAILSAFE = True
        pyautogui.PAUSE = recipe.get("settings", {}).get("pause_between_actions", 0.15)
        self.pg = GuardedMouse(pyautogui, self.refocus_raintree)  # clicks pass through Autopilot's own windows
        guard_send_keys(self.refocus_raintree)                     # keys only ever go to Raintree
        self._rt_cache = (None, None)

    def detail(self, msg):
        """One line for this patient's detailed record. The Autopilot window keeps these out of sight and
        only shows them (and saves them) if the note does not finish properly."""
        msg = str(msg)
        for part in (getattr(self, "full_name", None) or "").split():  # the record never holds the full name
            if len(part) > 1:
                msg = re.sub(rf"\b{re.escape(part)}\b", part[0] + ".", msg, flags=re.I)
        line = f"{time.strftime('%H:%M:%S')}  {msg}"
        em = getattr(self, "emit", None)
        if em:
            try:
                em({"t": "detail", "m": line})
            except Exception:
                pass
        else:
            self.__dict__.setdefault("detail_lines", []).append(line)

    def popup_kind(self, words):
        """What sort of message is showing, in a few words (never the message's own text)."""
        if find_phrases(words, r"Simple\s+visit\s+counting|\bAuth\s*#"):
            return "payor/authorization Warning"
        if find_phrases(words, r"FOTO\s+Survey"):
            return "FOTO survey question"
        if find_phrases(words, BLOCK_RX):
            return "complete-prior-notes message"
        if find_phrases(words, self.ABANDON_RX):
            return "abandon-changes question"
        t = find_phrases(words, self.WARNING_TITLE)
        if t:
            return f"'{t[0]['text'].strip()}' box"
        if find_phrases(words, r"Would\s+you\s+like|Do\s+you\s+want|Are\s+you\s+sure"):
            return "Yes/No question"
        return "unrecognized"

    def landmarks(self, words=None):
        """A one-line description of what is on screen, for the record of a failed note. Only Raintree's own
        labels are named (screen names, tabs, boxes), never patient text or names."""
        try:
            words = words if words is not None else self.screen_words()
        except Exception as e:
            return f"(could not read the screen: {type(e).__name__})"
        seen = []
        if find_phrases(words, r"Dashboard\s+for"):
            seen.append("dashboard")
        if find_phrases(words, r"Draft\s+Clinical\s+Documents"):
            seen.append("drafts list")
        heads = find_phrases(words, r"note\s+for|visit:")
        if heads:
            try:
                mine = self.note_open_for_patient([" ".join(w["text"] for w in ws) for ws in screen_lines(words)],
                                                  self.patient_rx(), r"note\s+for|visit:")
            except Exception:
                mine = False
            seen.append("note heading (" + ("this patient" if mine else "NOT this patient, or unreadable") + ")")
        tabs = sorted({t["text"].strip().title() for t in find_phrases(words, self.NOTE_TABS)})
        if tabs:
            seen.append("tabs: " + "/".join(tabs))
        for label, rx in (("Histories boxes", self.HISTORY_TEXT), ("Foto not required", r"Foto\s+not\s+required"),
                          ("Reason label", r"\bReason\b"), ("Subjective Comments", r"Subjective\s+Comments"),
                          ("Prev/Done columns", r"\bPrev\b"), ("Assessment Comments", r"Assessment\s+Comments")):
            if find_phrases(words, rx):
                seen.append(label)
        if find_phrases(words, self.POPUP_WORDS) or self.warning_box(words):
            seen.append("pop-up: " + self.popup_kind(words))
        try:
            main, pid = self.rt_main()
            fg = foreground_handle()
            who = ("Raintree" if fg == main else "a Raintree pop-up window" if pid and window_pid(fg) == pid
                   else "the Autopilot bar" if window_pid(fg) in autopilot_pids() else "another program")
            seen.append("in front: " + who)
            base = getattr(self, "rt_baseline", None)
            pops = [w for w in self.rt_windows() if base is None or w[0] not in base]
            if pops:
                seen.append(f"Raintree pop-up windows: {len(pops)} ({', '.join(sorted({c for _h, c, _r in pops}))})")
        except Exception:
            pass
        covered = len(autopilot_cover_rects())
        seen.append(f"Autopilot bar: {'masked out (' + str(covered) + ' area)' if covered else 'hidden from screen reading'}")
        seen.append(f"{len(words)} words read")
        return "; ".join(seen) or "nothing recognizable"

    def refocus_raintree(self):
        """If an Autopilot window has the keyboard focus, put Raintree back in front before typing."""
        if self.win is None or sys.platform != "win32":
            return
        try:
            fg = foreground_handle()
            if fg and window_pid(fg) in autopilot_pids():
                self.win.set_focus()
                time.sleep(0.3)
        except Exception:
            pass

    def el_click(self, el, double=False):
        """A real click on an accessibility element, through any Autopilot window lying over it."""
        try:
            r = el.rectangle()
            x, y = (r.left + r.right) // 2, (r.top + r.bottom) // 2
        except Exception:
            x = y = None
        with pass_through(x, y):
            return el.double_click_input() if double else el.click_input()

    # ---- window + controls
    def connect(self, touch=True):
        from pywinauto import Desktop
        w = self.recipe["window"]
        backend = w.get("backend", "uia")
        handle = None
        proc = w.get("process")
        # Update 50: find Raintree straight from Windows first. Asking every open program through the
        # accessibility layer (the old way) can hang for minutes when any program on the PC is busy.
        try:
            fast = raintree_candidates(w.get("title_re", "raintree"), proc or "")
        except Exception:
            fast = []
        if len(fast) == 1 or (proc and fast):
            handle = fast[0][0]
            if not proc and fast[0][2]:  # remember the program file, so later runs never depend on the title
                try:
                    self.recipe["window"]["process"] = fast[0][2]
                    write_local(self.base_dir, {"window": {"process": fast[0][2]}})
                    say(f"  Raintree is {fast[0][2]}; saved in settings.local.json.")
                except Exception:
                    pass
        elif proc:
            mine = [x for x in app_windows(backend) if x["exe"].lower() == proc.lower()]
            if mine:
                rx = re.compile(w.get("title_re", ".*"), re.I)
                handle = next((x["handle"] for x in mine if rx.search(x["title"])), mine[0]["handle"])
            else:
                raise Abort(f"Raintree ({proc}) is not open. Open it to the schedule and try again.")
        if handle is None:
            rx = re.compile(w.get("title_re", "raintree"), re.I)
            match = [x for x in app_windows(backend) if rx.search(x["title"])]
            if len(match) == 1:
                handle = match[0]["handle"]
            elif not touch:
                raise Abort("Raintree is not identified yet (no remembered program, and its window title is not unique).")
            else:
                handle = self.choose_window(backend)
        self.win = Desktop(backend=backend).window(handle=handle)
        if touch:
            self.win.set_focus()
        if touch and w.get("maximize", True):  # use the whole screen, so nothing is pushed out of view
            try:
                wr = self.win.wrapper_object()
                if not wr.is_maximized():
                    wr.maximize()
                    time.sleep(1.0)
                    self.win.set_focus()
            except Exception:
                pass

    def choose_window(self, backend):
        """First run: let the user point at Raintree, then remember its program file."""
        wins = app_windows(backend)
        if not wins:
            raise Abort("No open windows found. Open Raintree to the schedule and try again.")
        say("\n  Which of these is Raintree? (You only need to answer this once.)")
        for k, x in enumerate(wins, 1):
            say(f"    {k:>2}. {x['title'][:70]}" + (f"   [{x['exe']}]" if x["exe"] else ""))
        while True:
            ans = input("  Type the number and press Enter (q = quit): ").strip().lower()
            if ans == "q":
                raise Abort("Stopped by user.")
            if ans.isdigit() and 1 <= int(ans) <= len(wins):
                pick = wins[int(ans) - 1]
                break
            say("  Type one of the numbers shown.")
        if pick["exe"]:
            self.recipe["window"]["process"] = pick["exe"]
            self.remember_window(pick["exe"])
        return pick["handle"]

    def remember_window(self, exe):
        """Save the chosen program in settings.local.json (updates never overwrite it)."""
        try:
            write_local(self.base_dir, {"window": {"process": exe}})
            say(f"  Saved. Autopilot will use {exe} from now on.\n")
        except Exception:
            say("  Could not save the choice; you may be asked again next time.\n")

    def find(self, target, timeout):
        spec = self.win.child_window(**target)
        try:
            spec.wait("exists visible", timeout=timeout)
        except Exception:
            raise StepError(f"Control not found within {timeout}s: {target}")
        return spec.wrapper_object()

    def wheel(self, x, y, notches):
        """Scroll the mouse wheel by whole notches (negative = down) over a point."""
        x, y = int(x), int(y)
        try:
            from pywinauto import mouse
            with pass_through(x, y):
                mouse.scroll(coords=(x, y), wheel_dist=notches)
        except Exception:
            self.pg.scroll(notches * 120, x=x, y=y)  # pyautogui counts 1/120ths of a notch on Windows

    def shot(self, region):
        return grab(region)

    def failsafe(self):
        stuck = WATCH.take_abort()
        if stuck:
            raise Stuck(f"Stuck: {stuck['error']} Moving on to the next patient.")
        if getattr(self, "stop_file", None) and Path(self.stop_file).exists():
            raise Abort("Stopped from the Autopilot window.")
        if getattr(self, "pause_file", None) and Path(self.pause_file).exists():
            self.wait_while_paused(self.pause_file)
        if esc_pressed():
            raise Abort("Stopped: Esc pressed.")
        if self.pg.position() == (0, 0):
            raise Abort("Stopped: mouse moved to the top-left corner.")

    def confirm(self, n, step):
        what = step.get("name") or f"{step['action']} {describe(step)}"
        ans = input(f"  Next: {what}.  "
                    "Enter = do it, s = skip, q = quit: ").strip().lower()
        if ans == "q":
            raise Abort("Stopped by user.")
        return ans != "s"

    # ---- actions
    def act_check(self, el, want):
        try:
            state = el.get_toggle_state()
        except Exception:
            raise StepError("This control has no checkbox state. Use 'click' if that is intended.")
        if (state == 1) == want:
            return "already " + ("checked" if want else "unchecked")
        self.el_click(el)
        time.sleep(0.25)
        if (el.get_toggle_state() == 1) != want:
            raise StepError("Clicked, but the checkbox did not change.")
        return "checked" if want else "unchecked"

    def act_type(self, el, text, append):
        from pywinauto.keyboard import send_keys
        import pyperclip
        el.set_focus()
        if not append:
            try:
                el.set_edit_text(text)
                return "set text"
            except Exception:
                pass
        pyperclip.copy(text)
        send_keys("^{END}" if append else "^a")
        send_keys("^v")
        return "pasted text"

    def act_select(self, el, value):
        from pywinauto.keyboard import send_keys
        try:
            el.select(value)
            return "selected"
        except Exception:
            self.el_click(el)
            time.sleep(0.3)
            send_keys(esc_keys(value) + "{ENTER}", with_spaces=True)
            return "selected by typing"

    def act_image(self, step, timeout):
        path = self.base_dir / step["image"]
        if not path.exists():
            raise StepError(f"Image file not found: {path}")
        import numpy as np
        import cv2
        tpl = cv2.imread(str(path))
        if tpl is None:
            raise StepError(f"Could not open image: {step['image']}")
        th, tw = tpl.shape[:2]
        conf = step.get("confidence", 0.9)
        end = time.time() + timeout
        while time.time() < end:
            self.failsafe()
            region = self.window_region()
            shot = cv2.cvtColor(np.array(self.shot(region))[:, :, :3], cv2.COLOR_RGB2BGR)
            if shot.shape[0] >= th and shot.shape[1] >= tw:
                if tpl.reshape(-1, 3).std(axis=0).max() < 2:  # plain one-color picture: compare colors directly
                    res = cv2.matchTemplate(shot, tpl, cv2.TM_SQDIFF_NORMED)
                    low, _, loc, _ = cv2.minMaxLoc(res)
                    best = 1 - low
                else:
                    res = cv2.matchTemplate(shot, tpl, cv2.TM_CCOEFF_NORMED)
                    _, best, _, loc = cv2.minMaxLoc(res)
                if best >= conf:
                    return SimpleNamespace(x=region[0] + loc[0] + tw // 2, y=region[1] + loc[1] + th // 2)
            time.sleep(0.4)
        raise StepError(f"Image not seen on screen: {step['image']}")

    def find_color(self, step):
        """Find small squares of one color in the EMR window, top to bottom."""
        import numpy as np
        import cv2
        reg = step.get("region", "window")
        if reg == "window":
            r = self.win.rectangle()
            region = (r.left, r.top, r.width(), r.height())
        elif isinstance(reg, list) and len(reg) == 4:
            region = tuple(reg)
        else:
            region = None
        img = self.shot(region)
        arr = np.array(img)[:, :, :3].astype(int)
        target = np.array(step.get("color", [255, 255, 0]))
        tol = step.get("tolerance", 40)
        mask = (np.abs(arr - target).max(axis=2) <= tol).astype("uint8")
        n, _, stats, _ = cv2.connectedComponentsWithStats(mask, connectivity=8)
        lo, hi = step.get("min_size", 6), step.get("max_size", 30)
        ox, oy = (region[0], region[1]) if region else (0, 0)
        dx, dy = step.get("offset", [0, 0])
        hits = []
        for i in range(1, n):
            x, y, w, h, area = (int(v) for v in stats[i])
            if lo <= w <= hi and lo <= h <= hi and 0.6 <= w / h <= 1.6 and area >= 0.6 * w * h:
                hits.append((ox + x + w // 2 + dx, oy + y + h // 2 + dy))
        hits.sort(key=lambda pt: (pt[1], pt[0]))
        return hits

    def pick_point(self, step, hits, default="ask"):
        pick = step.get("pick", default)
        if pick == "only" and len(hits) != 1:
            raise StepError(f"Expected exactly one match, found {len(hits)}.")
        if pick in ("first", "only") or (pick == "ask_if_many" and len(hits) == 1):
            return hits[0]
        for k, (x, y) in enumerate(hits, 1):
            self.pg.moveTo(x, y, duration=0.3)
            ans = input(f"  Match {k} of {len(hits)} is under the mouse. "
                        "Enter = open it, n = next, q = quit: ").strip().lower()
            if ans == "q":
                raise Abort("Stopped by user.")
            if ans != "n":
                return (x, y)
        raise StepError("No visit chosen.")

    def window_region(self):
        """Raintree's window on screen. Update 63: asked from Windows directly when possible (that never waits on
        Raintree); the accessibility layer can fail while Raintree is busy ("An event was unable to invoke any of
        the subscribers"), and one such failure used to stop the whole run."""
        h = (getattr(self, "_rt_cache", (None, None)) or (None, None))[0]
        if h and sys.platform == "win32":
            try:
                import ctypes
                from ctypes import wintypes
                r = wintypes.RECT()
                if ctypes.windll.user32.IsWindow(h) and ctypes.windll.user32.GetWindowRect(h, ctypes.byref(r)) \
                        and r.right - r.left > 100 and r.bottom - r.top > 100:
                    self._last_region = (r.left, r.top, r.right - r.left, r.bottom - r.top)
                    return self._last_region
            except Exception:
                pass
        try:
            r = self.win.rectangle()
            self._last_region = (r.left, r.top, r.width(), r.height())
            try:
                self.rt_main()   # remember the window's handle for next time
            except Exception:
                pass
            return self._last_region
        except Exception:
            if getattr(self, "_last_region", None):
                return self._last_region   # Raintree is busy: it hasn't moved
            raise

    def find_patient(self, step):
        """Screen points where the patient's name appears. Text first, then OCR."""
        if not self.patient:
            raise StepError("No patient given. Use --patient \"First L\".")
        rx = patient_regex(*self.patient)
        found = []
        for el in self.win.descendants():
            try:
                name = el.element_info.name or ""
                if not rx.search(name):
                    continue
                r = el.rectangle()
                if r.width() > 0 and r.height() > 0:
                    found.append(r)
            except Exception:
                continue
        # keep the innermost controls: drop any that contain a smaller match
        found.sort(key=lambda r: r.width() * r.height())
        inner = []
        for r in found:
            if not any(r.left <= q.left and q.right <= r.right and r.top <= q.top
                       and q.bottom <= r.bottom for q in inner):
                inner.append(r)
        dx, dy = step.get("offset", [0, 0])
        hits = [((r.left + r.right) // 2 + dx, (r.top + r.bottom) // 2 + dy) for r in inner]
        if not hits and step.get("ocr_fallback", True):
            hits = self.ocr_patient(rx, dx, dy)
        hits.sort(key=lambda pt: (pt[1], pt[0]))
        return hits

    def ocr_patient(self, rx, dx, dy):
        region = self.window_region()
        img = self.shot(region)
        scale = 2.0
        img = img.resize((int(img.width * scale), int(img.height * scale)))
        data = read_screen_words(img, self.recipe)
        return [(region[0] + x + dx, region[1] + y + dy) for x, y in ocr_matches(data, rx, scale)]

    # ---- reading words on screen (for screens Raintree draws as pictures)
    def screen_words(self, region=None):
        region = region or self.window_region()
        img = self.shot(region)
        big = max(img.width, img.height)
        scale = max(1.0, min(2.0, 3900 / big))  # enlarge small text, but stay within the reader's limit
        if scale < 1.1:
            scale = 1.0
        if scale != 1.0:
            img = img.resize((int(img.width * scale), int(img.height * scale)))
        data = read_screen_words(img, self.recipe)
        words = []
        for k, t in enumerate(data["text"]):
            if not t or not t.strip():
                continue
            l = region[0] + data["left"][k] / scale
            tp = region[1] + data["top"][k] / scale
            w = data["width"][k] / scale
            h = max(1.0, data["height"][k] / scale)
            words.append({"text": t.strip(), "left": l, "top": tp, "right": l + w, "bottom": tp + h,
                          "cx": l + w / 2, "cy": tp + h / 2, "h": h,
                          "line": (data["block_num"][k], data["par_num"][k], data["line_num"][k])})
        return drop_covered_words(words, autopilot_cover_rects())  # never Autopilot's own words

    def locate_text(self, step, words=None):
        """Find step['text'] on screen, optionally the one nearest step['near']."""
        words = words if words is not None else self.screen_words()
        hits = find_phrases(words, step["text"])
        if not hits and step.get("fuzzy"):
            hits = fuzzy_phrases(words, step["fuzzy"])
        if not hits and step.get("between"):
            a, b = step["between"]
            lefts = find_phrases(words, a) or fuzzy_phrases(words, a)
            rights = find_phrases(words, b) or fuzzy_phrases(words, b)
            pairs = [(l, r) for l in lefts for r in rights
                     if abs(l["cy"] - r["cy"]) < 0.7 * l["h"] and r["left"] > l["right"]]
            if pairs:
                l, r = min(pairs, key=lambda pr: pr[1]["left"] - pr[0]["right"])
                x = (l["right"] + r["left"]) / 2
                hits = [{"left": x, "right": x, "top": l["top"], "bottom": l["bottom"],
                         "cx": x, "cy": (l["cy"] + r["cy"]) / 2, "h": l["h"], "text": "(between)"}]
        if not hits:
            return None
        if step.get("near"):
            anchors = find_phrases(words, step["near"])
            if not anchors:
                return None
            return nearest(hits, anchors)
        if step.get("pick", "topmost") == "topmost":
            return min(hits, key=lambda h: (h["cy"], h["cx"]))
        if step.get("pick") == "bottommost":
            return max(hits, key=lambda h: (h["cy"], -h["cx"]))
        return hits[0]

    def tab_row_hit(self, step):
        """The tab label, but only where it sits in the note's row of tabs (never other text)."""
        words = self.screen_words()
        cands = find_phrases(words, step["text"]) or (fuzzy_phrases(words, step["fuzzy"]) if step.get("fuzzy") else [])
        rows = rows_by_y(words)

        def in_tab_row(b):
            """Update 65: the row is every word at the tab's height, not the reader's own "line". Windows' reader
            often returns a widely spaced row of tabs as separate pieces (more so at 125% scaling), and the old check
            looked only at the first piece at that height, so a real Assessment tab was turned down."""
            same = [w for ws in rows for w in ws if abs(w["cy"] - b["cy"]) < 0.7 * max(b["h"], w["h"])]
            t = " ".join(w["text"] for w in sorted(same, key=lambda w: w["left"]))
            return len(set(m.lower() for m in re.findall(self.NOTE_TABS, t, re.I))) + \
                (1 if re.search(r"\bPlan\b", t) else 0) >= 3
        good = [b for b in cands if in_tab_row(b)]
        if good:
            hit = min(good, key=lambda b: b["cy"])
            self.learn_tab_spot(step, hit, words, in_tab_row)
            return hit
        if step.get("between"):  # unreadable label: the gap between its neighbours in the tab row
            hit = self.locate_text({"text": r"(?!x)x", "between": step["between"]}, words)
            if hit and in_tab_row(hit):
                return hit
        # update 70: Assessment has no keyboard shortcut (no Alt letter, and Ctrl+Tab doesn't move tabs), so two more
        # ways that don't need its label read: Windows accessibility, then its learned place next to another tab
        hit = self.uia_tab(step)
        if hit:
            return hit
        return self.tab_from_neighbour(step, words, in_tab_row)

    TAB_SPOTS = "tab_spots.json"   # where each tab sits next to the others (no patient data); never shipped

    def _tab_spots(self):
        try:
            return json.loads((Path(__file__).resolve().parent / self.TAB_SPOTS).read_text(encoding="utf-8"))
        except Exception:
            return {}

    def learn_tab_spot(self, step, hit, words, in_tab_row):
        """Remember where this tab sits next to every other tab in the row, in units of the text height, so
        the place still works at another size or display scaling."""
        name = step.get("fuzzy") or step.get("name", "")
        if not name:
            return
        h = max(1.0, hit["h"])
        rel = {}
        for w in words:
            m = re.fullmatch(self.NOTE_TABS + r"|Plan", w["text"].strip(" .,:"), re.I)
            if not m or w is hit or w["text"].strip().lower() == name.lower():
                continue
            if abs(w["cy"] - hit["cy"]) < 0.7 * max(h, w["h"]):
                rel[w["text"].strip(" .,:").title()] = [round((hit["cx"] - w["cx"]) / h, 3),
                                                       round((hit["cy"] - w["cy"]) / h, 3)]
        if len(rel) < 2:
            return
        spots = self._tab_spots()
        if spots.get(name) == rel:
            return
        spots[name] = rel
        try:
            (Path(__file__).resolve().parent / self.TAB_SPOTS).write_text(json.dumps(spots, indent=1), encoding="utf-8")
        except Exception:
            pass

    def tab_from_neighbour(self, step, words, in_tab_row):
        name = step.get("fuzzy") or step.get("name", "")
        rel = self._tab_spots().get(name) or {}
        if not rel:
            return None
        # the closest neighbours first (Activities and Goals for Assessment): the least room for error
        for nb, (dx, dy) in sorted(rel.items(), key=lambda kv: abs(kv[1][0])):
            for w in find_phrases(words, r"\b" + re.escape(nb) + r"\b"):
                if not in_tab_row(w):
                    continue
                h = max(1.0, w["h"])
                x, y = w["cx"] + dx * h, w["cy"] + dy * h
                self.detail(f"{name}: label not readable; clicking where it always sits next to {nb}")
                return {"left": x, "right": x, "top": y - h / 2, "bottom": y + h / 2, "cx": x, "cy": y, "h": h,
                        "text": f"(next to {nb})"}
        return None

    def uia_tab(self, step):
        """The tab as Windows accessibility sees it (if Raintree's tabs are exposed there)."""
        name = (step.get("fuzzy") or "").strip()
        if not name or self.mode == "dry" or not getattr(self, "win", None):
            return None
        for kind in ("TabItem", "Button", "Text"):
            for el in self.uia_items(kind):
                try:
                    if (el.element_info.name or "").strip().lower() != name.lower():
                        continue
                    r = el.rectangle()
                    if r.width() < 5 or r.height() < 5:
                        continue
                    if not el.is_visible():
                        continue
                    h = r.height()
                    self.detail(f"{name}: found through Windows accessibility ({kind})")
                    return {"left": r.left, "right": r.right, "top": r.top, "bottom": r.bottom,
                            "cx": (r.left + r.right) / 2, "cy": (r.top + r.bottom) / 2, "h": h, "text": name}
                except Exception:
                    continue
        return None

    def click_tab(self, n, step, timeout):
        """Click a note tab. The tabs are at the top of the note, so scroll the page up to find
        them; then confirm the tab really opened (its own heading or list appears)."""
        confirmed = False
        if step.get("keys"):  # Raintree's own shortcut (Alt+S Subjective, Alt+A Activities, Alt+C Charges)
            from pywinauto.keyboard import send_keys
            if self.mode == "step":
                if not self.confirm(n, step):
                    return "skipped"
                confirmed = True
            send_keys(step["keys"])
            time.sleep(step.get("settle", 1.5))
            if not step.get("expect"):
                return f"pressed {step.get('keys_label', step['keys'])}"
            if find_phrases(self.screen_words(), step["expect"]) or \
                    self.find_with_scroll(lambda: find_phrases(self.screen_words(), step["expect"]) or None, step):
                return f"opened the tab ({step.get('keys_label', step['keys'])})"
            say(f"    ({step.get('keys_label', step['keys'])} didn't open the tab; clicking it instead)")
        for attempt in range(2):
            hit = self.tab_row_hit(step)
            for _ in range(4):
                if hit:
                    break
                if not self.scroll_page(15):
                    break
                hit = self.tab_row_hit(step)
            if not hit:
                raise StepError(f"Could not find the {step.get('name', 'tab')} in the row of tabs, even after scrolling up.")
            if self.mode == "step" and attempt == 0 and not confirmed and not self.confirm(n, step):
                return "skipped"
            self.pg.click(int(hit["cx"]), int(hit["cy"]))
            time.sleep(step.get("settle", 1.5))
            if not step.get("expect"):
                return "clicked"
            words = self.screen_words()
            if find_phrases(words, step["expect"]):
                return "opened the tab"
            if self.find_with_scroll(lambda: find_phrases(self.screen_words(), step["expect"]) or None, step):
                return "opened the tab"
        raise StepError(f"Clicked the {step.get('name', 'tab')}, but it didn't open. Check that tab by hand.")

    # ---------- Windows accessibility (checkboxes, dropdowns, list headers that Raintree exposes)
    def uia_items(self, control_type):
        try:
            return list(self.win.descendants(control_type=control_type))
        except Exception:
            return []

    def uia_checkbox(self, name_rx):
        rx = re.compile(name_rx, re.I)
        for el in self.uia_items("CheckBox"):
            try:
                if rx.search(el.element_info.name or ""):
                    return el
            except Exception:
                continue
        return None

    @staticmethod
    def combo_value(c):
        for get in (lambda: c.selected_text(), lambda: c.iface_value.CurrentValue,
                    lambda: c.window_text(), lambda: c.element_info.name):
            try:
                v = get()
                if v and str(v).strip():
                    return str(v)
            except Exception:
                continue
        return ""

    def uia_combo_beside(self, checkbox):
        """The dropdown on the same row as a checkbox, to its right (e.g. Reason beside Foto not required)."""
        try:
            br = checkbox.rectangle()
        except Exception:
            return None
        bcy, bh = (br.top + br.bottom) / 2, max(br.height(), 14)
        row = []
        for c in self.uia_items("ComboBox"):
            try:
                r = c.rectangle()
                if abs((r.top + r.bottom) / 2 - bcy) < bh and r.left > br.left:
                    row.append((r.left - br.right, c))
            except Exception:
                continue
        return min(row, key=lambda t: t[0])[1] if row else None

    def uia_select_reason(self, n, step):
        """Choose the reason in the dropdown by its name and read the value back. None = not possible."""
        from pywinauto.keyboard import send_keys
        box = self.uia_checkbox(step.get("uia_near", r"Foto\s+not\s+required"))
        combo = self.uia_combo_beside(box) if box is not None else None
        if combo is None:
            return None
        opt = re.compile(step["option"], re.I)
        if opt.search(self.combo_value(combo)):
            return "already selected (accessibility)"
        if self.mode == "dry":
            return "found the dropdown (accessibility)"
        if self.mode == "step" and not self.confirm(n, step):
            return "skipped"
        self.edited = True
        try:  # pick the item by its text
            items = [t for t in combo.texts() if t and opt.search(t)]
            if items:
                combo.select(items[0])
                time.sleep(0.6)
                if opt.search(self.combo_value(combo)):
                    return "selected by name (accessibility)"
        except Exception:
            pass
        rows = int(step.get("rows_down", 4))  # your way: open it, Down N, Enter
        try:
            self.el_click(combo)
            time.sleep(0.7)
            send_keys("{DOWN}" * rows)
            time.sleep(0.4)
            send_keys("{ENTER}")
            time.sleep(0.8)
            if opt.search(self.combo_value(combo)):
                return f"selected ({rows} rows down, confirmed by accessibility)"
        except Exception:
            pass
        return None

    def uia_grid_headers(self, step):
        """Prev and Done column headers from accessibility: exact positions, no reading needed."""
        prev_rx = re.compile(step.get("prev_header", r"^prev"), re.I)
        done_rx = re.compile(step.get("done_header", r"^don"), re.I)
        prev = done = None
        for el in self.uia_items("HeaderItem"):
            try:
                name = (el.element_info.name or "").strip()
                r = el.rectangle()
            except Exception:
                continue
            if r.width() <= 0 or r.height() <= 0:
                continue
            box = {"left": r.left, "right": r.right, "top": r.top, "bottom": r.bottom,
                   "cx": (r.left + r.right) / 2, "cy": (r.top + r.bottom) / 2, "text": name}
            if prev is None and prev_rx.match(name):
                prev = box
            elif done is None and done_rx.match(name):
                done = box
        return (prev, done) if prev and done else None

    def color_button(self, spec, words):
        """A wide button found by its color, used when its label can't be read. It must sit below
        spec['below'] and clearly above spec['above'] (e.g. never near Post and Sign)."""
        import numpy as np
        import cv2
        region = self.window_region()
        img = np.array(self.shot(region))[:, :, :3].astype(int)
        mask = (np.abs(img - np.array(spec["rgb"])).max(axis=2) <= spec.get("tolerance", 18)).astype("uint8")
        n, _, stats, _ = cv2.connectedComponentsWithStats(mask, connectivity=8)
        lo = [b["bottom"] for b in find_phrases(words, spec["below"])] if spec.get("below") else []
        hi = [b["top"] for b in find_phrases(words, spec["above"])] if spec.get("above") else []
        if spec.get("below") and not lo:
            return None
        if spec.get("above") and not hi:
            return None  # can't confirm it is safely away from that button
        best = None
        for i in range(1, n):
            x, y, w, h, area = (int(v) for v in stats[i])
            if w < spec.get("min_width", 150) or not 10 <= h <= 60 or area < 0.7 * w * h:
                continue
            cx, cy = region[0] + x + w / 2, region[1] + y + h / 2
            if lo and cy < min(lo):
                continue
            if hi and region[1] + y + h > min(hi) - spec.get("gap", 20):
                continue
            if best is None or w * h > best[2]:
                best = (cx, cy, w * h)
        return {"cx": best[0], "cy": best[1], "h": 14, "text": "(by color)"} if best else None

    # plain headings on the note page (never text boxes) to turn the mouse wheel over
    PAGE_ANCHORS = [r"Pain\s+Rating", r"Contraindications", r"Subjective\s+Comments", r"Questionnaires",
                    r"Medications\s+Reviewed", r"Patient.s\s+Response", r"Daily\s+Assessment",
                    r"Diagnosis", r"Activity\s+Comments", r"Total\s+Time", r"Claim\s+Information",
                    r"Note\s+Type"]

    def scroll_page(self, notches):
        """Scroll the note page by turning the wheel over a heading, and check the page really moved
        (the heading changed position). Returns True if it moved."""
        words = self.screen_words()
        cands = [(rx, b) for rx in self.PAGE_ANCHORS for b in find_phrases(words, rx)]
        pref = getattr(self, "_scroll_anchor", None)
        cands.sort(key=lambda c: c[0] != pref)
        for rx, b in cands[:5]:
            self.failsafe()
            WATCH.beat()   # update 65: a long check that is still scrolling is not stuck
            self.wheel(b["cx"], b["cy"], notches)
            time.sleep(0.7)
            now = find_phrases(self.screen_words(), rx)
            if not now or all(abs(n["cy"] - b["cy"]) > 0.5 * b["h"] for n in now):
                self._scroll_anchor = rx
                return True
        return False

    def find_with_scroll(self, finder, step):
        """Run finder(); if nothing is found, scroll the page down until it stops moving, then up."""
        hit = finder()
        if hit or not step.get("scroll_to_find", True):
            return hit
        for notches, tries in ((-5, 6), (5, 12)):
            for _ in range(tries):
                if not self.scroll_page(notches):
                    break  # reached the end in this direction
                hit = finder()
                if hit:
                    return hit
        return None

    def wait_for_text(self, step, timeout):
        end = time.time() + timeout
        while True:
            self.failsafe()
            hit = self.locate_text(step)
            if hit or time.time() >= end:
                return hit
            time.sleep(0.5)

    def not_covered(self, box):
        """Stop rather than judge pixels that show the Autopilot bar instead of Raintree."""
        if overlaps_rects(box, autopilot_cover_rects()):
            raise StepError("The Autopilot bar was covering this spot, so it couldn't be checked. "
                            "Check it by hand (and drag the bar off Raintree's controls).")

    def dark_fraction(self, cx, cy, size):
        import numpy as np
        half = max(3, int(size / 2))
        self.not_covered((cx - half, cy - half, cx + half, cy + half))
        img = np.array(self.shot((int(cx - half), int(cy - half), 2 * half, 2 * half)).convert("L"))
        return float((img < 90).mean())

    def has_content(self, cx, cy, w, h):
        import numpy as np
        self.not_covered((cx - w / 2, cy - h / 2, cx + w / 2, cy + h / 2))
        img = np.array(self.shot((int(cx - w / 2), int(cy - h / 2), max(2, int(w)), max(2, int(h)))).convert("L"))
        return float(img.std()) > 18

    def read_note_date(self):
        """The note's date from the 'Date/Time' field near the top of the note."""
        words = self.screen_words()
        lab = find_phrases(words, r"Date\s*/\s*Time")
        if not lab:
            return None
        l = min(lab, key=lambda b: b["cy"])
        for w in sorted(words, key=lambda w: w["left"]):
            if abs(w["cy"] - l["cy"]) < 0.7 * l["h"] and w["left"] > l["right"]:
                d = long_date(w["text"])
                if d:
                    return d
        return None

    SELECT_ALL = ("^a", "^{HOME}^+{END}")

    def copy_box_text(self, keys=None):
        """Select everything in the box with `keys` (default: the method that worked) and copy it."""
        from pywinauto.keyboard import send_keys
        import pyperclip
        sentinel = "\u2063autopilot\u2063"
        pyperclip.copy(sentinel)
        send_keys(keys or getattr(self, "select_keys", None) or self.SELECT_ALL[0])
        time.sleep(0.3)
        send_keys("^c")
        time.sleep(0.4)
        got = pyperclip.paste()
        return None if got == sentinel else got

    def copy_all_text(self):
        """Try each way of selecting all, keep the one that copies the most text."""
        best, best_keys = None, None
        for keys in self.SELECT_ALL:
            got = self.copy_box_text(keys)
            if got is not None and (best is None or len(got.strip()) > len(best.strip())):
                best, best_keys = got, keys
        self.select_keys = best_keys
        return best

    def patient_rx(self):
        if getattr(self, "full_name", None):
            return full_name_regex(self.full_name)
        return patient_regex(*self.patient)

    def drafts_list_spot(self, step):
        """Where to turn the wheel to scroll the drafts list, and a signature of what it shows."""
        cfg = step["list"]
        words = self.screen_words()
        heads = find_phrases(words, cfg["heading"]) or fuzzy_phrases(words, cfg.get("heading_fuzzy", "Draft Clinical Documents"))
        if not heads:
            return None, None
        head = min(heads, key=lambda b: (b["cy"], b["cx"]))
        below = [w for w in words if w["cy"] > head["bottom"] + 0.3 * head["h"] and abs(w["cx"] - head["cx"]) < 30 * head["h"]]
        sig = tuple(w["text"] for w in sorted(below, key=lambda w: (round(w["cy"]), w["left"])))
        return (head["cx"], head["bottom"] + 8 * head["h"]), sig

    def find_drafts(self, step):
        """Look for the patient's drafts, scrolling the list from the top if they aren't in view."""
        drafts = self.patient_in_list(step, all_drafts=True)
        if drafts:
            return drafts
        spot, sig = self.drafts_list_spot(step)
        if not spot:
            return []
        seen = list(getattr(self, "list_seen", []))
        for _ in range(6):  # to the top of the list
            self.wheel(*spot, 15)
            time.sleep(0.6)
            _, s2 = self.drafts_list_spot(step)
            if s2 == sig:
                break
            sig = s2
        drafts = self.patient_in_list(step, all_drafts=True)
        if drafts:
            return drafts
        for _ in range(step["list"].get("max_pages", 12)):
            self.failsafe()
            self.wheel(*spot, -3)
            time.sleep(0.6)
            _, s2 = self.drafts_list_spot(step)
            if s2 == sig:
                break  # the list stopped moving: this is the bottom
            sig = s2
            drafts = self.patient_in_list(step, all_drafts=True)
            seen += [t for t in getattr(self, "list_seen", []) if t not in seen]
            if drafts:
                return drafts
        self.list_seen = seen
        return []

    def patient_in_list(self, step, all_drafts=False):
        """Find the patient in a list under a heading (the dashboard's Draft Clinical Documents).
        Only rows containing row_must_have (e.g. Daily Note) count; picks the latest date.
        Lists beside it (e.g. Signed Off) are excluded."""
        cfg = step["list"]
        words = self.screen_words()
        heads = find_phrases(words, cfg["heading"]) or fuzzy_phrases(words, cfg.get("heading_fuzzy", "Draft Clinical Documents"))
        if not heads:
            return [] if all_drafts else ([], None)
        head = min(heads, key=lambda b: (b["cy"], b["cx"]))
        h = head["h"]
        line = [w for w in words if abs(w["cy"] - head["cy"]) < 0.7 * h]
        right = [w["left"] for w in line if w["left"] > head["right"] + h]
        left = [w["right"] for w in line if w["right"] < head["left"] - h]
        x_hi = min(right) - 2 * h if right else float("inf")   # stop before the next panel
        x_lo = max(left) + 2 * h if left else float("-inf")
        below = [w for w in words if w["cy"] > head["bottom"] + 0.3 * h and x_lo <= w["cx"] <= x_hi]
        rx = patient_regex(*self.patient)
        date_rx = re.compile(r"\b(\d{1,2})[-/](\d{1,2})[-/](\d{2,4})\b")
        found, names = [], {}
        self.list_seen = [" ".join(w["text"] for w in ws) for ws in screen_lines(below)]
        # is the Description column on screen at all (narrow laptop screens can push it out of view)?
        desc_visible = bool(find_phrases(below, r"\bDaily\b|\bNote\b|Progress|Cancel|Letter|Evaluation|"
                                                r"Discharge|Necessity|\bDescription\b"))
        hits = find_phrases(below, rx) or fuzzy_name_hits(below, *self.patient)
        for b in hits:
            row = sorted((w for w in below if abs(w["cy"] - b["cy"]) < 0.6 * h), key=lambda w: w["left"])
            text = " ".join(w["text"] for w in row)
            must = cfg.get("row_must_have")
            if must and not (re.search(must, text, re.I) or fuzzy_phrases(row, "Daily Note")):
                if desc_visible:
                    continue  # a different kind of draft (Progress Note, Document Cancel, ...)
                self.require_daily_heading = True  # can't see Description: check the note heading instead
            m = date_rx.search(text)
            key = (int(m.group(3)) % 100, int(m.group(1)), int(m.group(2))) if m else (-1, 0, 0)
            full = name_key(b["text"])
            names[full.lower()] = full
            found.append((key, b, m.group(0) if m else "no date"))
        if len(names) > 1:
            full = sorted(names.values())
            tips = suggest_prefixes(self.patient[0], full)
            raise StepError(f"{self.patient[0]} {self.patient[1]} matches {len(full)} patients ("
                            + ", ".join(full) + "). Type more of the last name: " + " or ".join(tips) + ".")
        if not found:
            return [] if all_drafts else ([], None)
        self.full_name = next(iter(names.values()))
        private_name(self.full_name)
        found.sort(key=lambda f: f[0], reverse=cfg.get("pick", "earliest") == "latest")
        dx, dy = step.get("offset", [0, 0])
        drafts = [((int(b["cx"] + dx), int(b["cy"] + dy)), date) for _, b, date in found]
        if all_drafts:
            return drafts
        which = cfg.get("pick", "earliest")
        extra = f", {len(found)} drafts, opened the {which}" if len(found) > 1 else ""
        return [drafts[0][0]], f"in Draft Clinical Documents, dated {drafts[0][1]}{extra}"

    def names_patient(self, text, rx):
        if rx.search(text):
            return True
        return bool(getattr(self, "full_name", None)) and line_names(text, self.full_name)

    def note_open_for_patient(self, lines, rx, line_rx):
        """The note is open for this patient: its title names them ('Daily Note for/tor ...'), or the
        note's tab row is showing and 'Patient <name>' (Patient Information) or the name is on screen."""
        if any(re.search(line_rx, t, re.I) and self.names_patient(t, rx) for t in lines):
            return True
        if any(re.search(r"note\s+[ft]or\b", t, re.I) and self.names_patient(t, rx) for t in lines):
            return True  # the title can read 'tor' when it is half under the toolbar
        tabs = sum(bool(re.search(self.NOTE_TABS, t, re.I)) for t in lines)
        tab_row = any(len(re.findall(self.NOTE_TABS, t, re.I)) >= 3 for t in lines)
        if not (tab_row or tabs >= 3):
            return False
        if getattr(self, "require_daily_heading", False) and not any(re.search(r"daily\s+note", t, re.I) for t in lines):
            return False
        if any(re.search(r"draft\s+clinical\s+documents", t, re.I) for t in lines):
            return False  # still on the dashboard
        return any(self.names_patient(t, rx) for t in lines) or self.name_pair_on_screen()

    def name_pair_on_screen(self, words=None):
        """First name with the last name just to its right on the same row, however the reader
        grouped the lines (it sometimes splits 'Patient Donna' and 'Revis' apart)."""
        from difflib import SequenceMatcher
        full = getattr(self, "full_name", None)
        if not full or len(full.split()) < 2:
            return False
        f, l = _norm(" ".join(full.split()[:-1])), _norm(full.split()[-1])
        like = lambda a, b: a[:1] == b[:1] and SequenceMatcher(None, a, b).ratio() >= 0.75
        words = words if words is not None else self.screen_words()
        for w in words:
            if not like(_norm(w["text"]), f):
                continue
            for v in words:
                if v is w or abs(v["cy"] - w["cy"]) > 0.6 * w["h"]:
                    continue
                if 0 <= v["left"] - w["right"] <= 2.5 * w["h"] and like(_norm(v["text"]), l):
                    return True
        return False

    POPUP_WORDS = (r"FOTO\s+Survey\s+is\s+due|Would\s+you\s+like|Do\s+you\s+want|Are\s+you\s+sure|"
                   r"Simple\s+visit\s+counting|\bAuth\s*#\s*:|"
                   r"\bAlert\s+For\b|Mark\s+as\s+Read|Clinical\s+Concern")   # update 67: the patient Alert window   # the last two: the payor Warning (update 50)
    POPUP_TEXT = POPUP_WORDS + r"|^\s*(OK|Yes\s+No|OK\s+Cancel|Yes\s+No\s+Cancel)\s*$"
    WARNING_TITLE = r"^\s*(Warning|Alert|Information|Message)\s*$"

    def warning_box(self, words):
        """A Raintree message drawn inside its own window: a 'Warning' (or Alert...) title with an OK under it."""
        titles = find_phrases(words, self.WARNING_TITLE)
        oks = find_phrases(words, r"^\s*(OK|Okay)\s*$")
        return any(o["cy"] > t["cy"] for t in titles for o in oks)

    def popup_evidence(self, words=None):
        """A pop-up is really there: a new Raintree window, or a message's own words on screen.
        (Stricter than popup_showing, which also trusts the focus; used while waiting for a note to open.)"""
        try:
            if self.window_popups():
                return True
        except Exception:
            pass
        words = words if words is not None else self.screen_words()
        return bool(find_phrases(words, self.POPUP_WORDS)) or self.warning_box(words)

    def raintree_popup_in_front(self):
        """(hwnd, rect) of a small Raintree window that has the focus (a message over the dashboard), or None."""
        try:
            main, pid = self.rt_main()
            fg = foreground_handle()
            if not fg or not pid or fg == main or window_pid(fg) != pid:
                return None
            for h, _cls, rect in self.rt_windows():
                if h == fg:
                    return h, rect
        except Exception:
            pass
        return None
    HISTORY_TEXT = r"Portal\s+Records|Medical\s+History|Confirm\s+Portal\s+Data|Transfer\s+Portal\s+Data"

    def rt_main(self):
        try:
            h = self.win.wrapper_object().handle
            self._rt_cache = (h, window_pid(h))  # for the watchdog, which must never call into Raintree itself
            return self._rt_cache
        except Exception:
            cache = getattr(self, "_rt_cache", (None, None)) or (None, None)
            if cache[0] and sys.platform == "win32":
                try:
                    import ctypes
                    if ctypes.windll.user32.IsWindow(cache[0]):
                        return cache   # Raintree is busy, but it's the same window
                except Exception:
                    pass
            return None, None

    def rt_windows(self):
        """Raintree's own visible windows other than the main one (handle, class, rect)."""
        main, pid = self.rt_main()
        if not pid:
            return []
        try:
            mr = self.win.wrapper_object().rectangle()
            main_area = max(1, mr.width() * mr.height())
        except Exception:
            main_area = None
        out = []
        for h, cls, (l, t, r, b) in process_windows(pid):
            if h == main or cls in NOT_POPUPS or (r - l) < 40 or (b - t) < 20:
                continue
            if main_area and (r - l) * (b - t) > 0.6 * main_area:
                continue  # as big as Raintree itself: a window, not a pop-up
            out.append((h, cls, (l, t, r, b)))
        return out

    def remember_normal_windows(self):
        """Raintree's windows as they are now (on the dashboard): these are not pop-ups."""
        self.rt_baseline = {h for h, _, _ in self.rt_windows()}

    def window_popups(self):
        base = getattr(self, "rt_baseline", None)
        if base is None:
            return []
        return [w for w in self.rt_windows() if w[0] not in base]

    # ---- pop-ups: click OK on every one so the note can open
    def popup_buttons(self, h):
        """[(label, control)] for the buttons of one pop-up window, read through Windows itself."""
        from pywinauto import Desktop
        for backend in ("win32", "uia"):
            out = []
            try:
                w = Desktop(backend=backend).window(handle=h)
                for c in w.descendants():
                    try:
                        label = (c.window_text() or "").strip()
                        if not label:
                            continue
                        if backend == "win32":
                            if not re.search(r"button|bitbtn", c.class_name() or "", re.I):
                                continue
                        elif c.element_info.control_type != "Button":
                            continue
                    except Exception:
                        continue
                    out.append((label, c))
            except Exception:
                pass
            if out:
                return out
        return []

    def popup_text(self, h):
        """Whatever words Windows will give for a pop-up (its title and any labels that are real controls)."""
        from pywinauto import Desktop
        parts = []
        for backend in ("win32", "uia"):
            try:
                w = Desktop(backend=backend).window(handle=h)
                parts.append(w.window_text() or "")
                for c in w.descendants():
                    try:
                        parts.append(c.window_text() or "")
                    except Exception:
                        pass
            except Exception:
                pass
            if any(x.strip() for x in parts):
                break
        return " ".join(x for x in parts if x and x.strip())

    def note_if_blocking(self, text):
        """Remember a 'please complete prior notes' message, because clicking OK makes it vanish."""
        if text and re.search(BLOCK_RX, text, re.I):
            self.blocked_seen = True

    def press_screen_ok(self, rect=None, words=None):
        """Click an 'OK' that can be read on screen (inside rect, or inside Raintree's window)."""
        fg = foreground_handle()
        main, pid = self.rt_main()
        if fg and pid and window_pid(fg) != pid:
            return None  # another program is in front: never click on top of it
        if words is None:
            region = (rect[0], rect[1], rect[2] - rect[0], rect[3] - rect[1]) if rect else None
            words = self.screen_words(region)
        self.note_if_blocking(" ".join(w["text"] for w in words))
        oks = find_phrases(words, r"^\s*(OK|Okay|Continue)\s*$")   # update 67: Continue (the patient Alert)
        if rect:
            oks = [b for b in oks if rect[0] <= b["cx"] <= rect[2] and rect[1] <= b["cy"] <= rect[3]]
        if not oks:
            return None
        if rect:
            mx, my = (rect[0] + rect[2]) / 2, (rect[1] + rect[3]) / 2
        else:
            wl, wt, ww, wh = self.window_region()
            mx, my = wl + ww / 2, wt + wh / 2
        b = min(oks, key=lambda b: (b["cx"] - mx) ** 2 + (b["cy"] - my) ** 2)
        self.pg.click(int(b["cx"]), int(b["cy"]))
        time.sleep(0.8)
        return "clicked OK on screen"

    def press_popup_ok(self, h, rect, step=None):
        """Close one pop-up window. Your rule (update 68): Enter 5 times, then Esc 2 times. Only if neither closes
        it: its OK button (through Windows), then an OK read off the screen.
        Keys are only ever sent when the pop-up itself has the focus. Returns how it was closed, or None."""
        from pywinauto.keyboard import send_keys
        step = step or {}
        text = self.popup_text(h)
        self.note_if_blocking(text)
        try:
            from pywinauto import Desktop
            Desktop(backend="win32").window(handle=h).set_focus()
        except Exception:
            pass
        time.sleep(0.3)
        cls = ""
        try:
            cls = [c for hh, c, _r in self.rt_windows() if hh == h][0]
        except Exception:
            pass
        # update 68 (your rule): Enter 5 times, then Esc 2 times (only while the pop-up itself has the focus)
        for k in range(1, ALERT_ENTERS + ALERT_ESCS + 1):
            if not window_alive(h):
                break
            if foreground_handle() != h:
                try:
                    from pywinauto import Desktop
                    Desktop(backend="win32").window(handle=h).set_focus()
                except Exception:
                    pass
                time.sleep(0.3)
                if foreground_handle() != h:
                    break
            key = alert_key(k)
            send_keys(key)
            time.sleep(1.0)
            if not window_alive(h):
                name = "Enter" if key == "{ENTER}" else "Esc"
                self.detail(f"pop-up window ({cls or 'unknown kind'}) closed with {name} (press {k})")
                return f"{name} ({k})"
        btns = self.popup_buttons(h)
        i = pick_popup_button([t for t, _ in btns], step.get("popup_buttons"))
        if i is not None:
            label, ctl = btns[i]
            for how in ("click", "invoke", "click_input"):
                try:
                    getattr(ctl, how)()
                except Exception:
                    continue
                time.sleep(0.6)
                if not window_alive(h):
                    self.detail(f"pop-up window ({cls or 'unknown kind'}): Enter didn't close it; pressed {label}")
                    return f"pressed {label}"
        try:
            by_eye = self.press_screen_ok(rect)
        except Exception:
            by_eye = None
        time.sleep(0.4)
        if by_eye and not window_alive(h):
            self.detail(f"pop-up window ({cls or 'unknown kind'}): Enter didn't close it; {by_eye}")
            return by_eye
        self.detail(f"pop-up window ({cls or 'unknown kind'}, buttons read: {len(btns)}) would not close "
                    f"(Enter 5x, Esc 2x and its OK tried)")
        return None

    def close_window_popups(self, max_popups=8, step=None):
        """Close every new Raintree window over the note by pressing OK (any kind; the wording doesn't
        matter). Windows from other programs are never touched; Raintree is brought back to the front."""
        closed = 0
        tried = set()
        for _ in range(max_popups):
            self.failsafe()
            pops = self.window_popups()
            if not pops:
                break
            h, _cls, rect = pops[-1]
            if h in tried:  # this one would not close: don't loop on it
                say("    A pop-up would not close (tried OK, Enter and Esc). Close it by hand.")
                break
            tried.add(h)
            main, pid = self.rt_main()
            fg = foreground_handle()
            if fg and pid and window_pid(fg) != pid and window_pid(h) != pid:
                break  # not a Raintree window
            how = self.press_popup_ok(h, rect, step)
            if how:
                closed += 1
                tried.discard(h)
                say(f"    pop-up closed ({how})")
                time.sleep(1.0)
        main, pid = self.rt_main()
        fg = foreground_handle()
        if fg and pid and window_pid(fg) != pid:
            try:
                self.win.set_focus()  # another program was in front of Raintree
            except Exception:
                pass
        return closed

    def popup_showing(self, words=None):
        """Is a pop-up in front of the note? A separate Raintree window in front, or pop-up text."""
        try:
            main = self.win.wrapper_object().handle
            fg = foreground_handle()
            if fg and main and fg != main and window_pid(fg) not in autopilot_pids():  # the Autopilot bar is no pop-up
                return True
        except Exception:
            pass
        words = words if words is not None else self.screen_words()
        return bool(find_phrases(words, self.POPUP_TEXT)) or self.warning_box(words)

    def clear_popups(self, step=None):
        """After a note opens: press OK on every pop-up that is showing (Enter when there is no OK), until
        the normal note shows on the Histories tab. Keys are never sent without a pop-up showing (Esc in
        a normal note leaves the note)."""
        from pywinauto.keyboard import send_keys
        step = step or {}
        last_key = None
        cleared, quiet, tries = self.close_window_popups(step.get("max_popups", 8), step), 0, 0
        for _ in range(step.get("max_popups", 8) * 3):
            self.failsafe()
            cleared += self.close_window_popups(step.get("max_popups", 8), step)
            words = self.screen_words()
            popup = self.popup_showing(words)
            history = bool(find_phrases(words, step.get("history_text", self.HISTORY_TEXT)))
            if not popup and history:
                return cleared, "on the Histories tab"
            if find_phrases(words, r"Dashboard\s+for|Draft\s+Clinical\s+Documents"):
                # on the dashboard a lone "OK" is just a button: only a real message (its own window in front,
                # its words, or a Warning title over an OK) is closed first
                if not (self.raintree_popup_in_front() or find_phrases(words, self.POPUP_WORDS)
                        or self.warning_box(words)):
                    return cleared, "back on the dashboard"
            if popup and cleared < step.get("max_popups", 8):
                self.note_if_blocking(" ".join(w["text"] for w in words))
                # a pop-up drawn inside Raintree's own window. Your rule (update 68): Enter 5 times, then Esc 2 times
                tries += 1
                key = alert_key(tries)
                if key is None:
                    say("    A pop-up would not close (Enter 5x and Esc 2x, twice). Close it by hand.")
                    return cleared, "a pop-up would not close"
                send_keys(key)
                how = last_key = ("Enter" if key == "{ENTER}" else "Esc") + f" ({tries})"
                self.detail(f"pop-up on screen ({self.popup_kind(words)}): {how}")
                say(f"    pop-up closed ({how})")
                cleared += 1
                time.sleep(step.get("popup_wait", 1.5))
                continue
            quiet += 1  # no pop-up seen and no Histories yet: still loading, or the note opened elsewhere
            if quiet >= step.get("quiet_checks", 4):
                return cleared, "no pop-ups seen"
            time.sleep(1.0)
        return cleared, "stopped after the maximum number of pop-ups"

    def wait_for_open(self, step, timeout):
        """'open' once the note heading shows this patient, 'blocked' if Raintree asks to complete prior
        notes, otherwise 'timeout'.

        Your rule (update 50): if Raintree seems stuck while the note is opening, press Enter to bring it up.
        The first Enter goes in after a few quiet seconds, then one every few seconds, up to 5 in all
        (recipe: enter_retries, enter_after, enter_every). After the 5th Autopilot waits a little longer,
        then gives up: the note is closed and the next patient starts. Enter is never pressed while a note
        is already showing (it could press a button inside it): that case just waits, as before."""
        from pywinauto.keyboard import send_keys
        rx = self.patient_rx()
        line_rx = (r"daily\s+note\s+for" if getattr(self, "require_daily_heading", False)
                   else step.get("opened_text", r"note\s+for|visit:"))
        block_rx = step.get("blocked_text", BLOCK_RX)
        retries = int(step.get("enter_retries", 15))   # update 65: Enter until the note comes up (was 5)
        every = float(step.get("enter_every", 3.0))
        final = float(step.get("enter_final_wait", 5.0))
        start = time.time()
        next_enter = start + float(step.get("enter_after", 4.0))
        last_enter = None
        self.open_enters = 0
        late = 0
        while True:
            self.failsafe()
            words = self.screen_words()
            lines = [" ".join(w["text"] for w in ws) for ws in screen_lines(words)]
            if self.note_open_for_patient(lines, rx, line_rx):
                self.detail(f"note came up after {time.time() - start:.0f}s"
                            + (f" and {self.open_enters} Enter press(es)" if self.open_enters else ""))
                return "open"
            if any(is_message_line(t, block_rx) for t in lines):
                self.detail("Raintree said a prior note must be completed first")
                return "blocked"
            if late < 20 and self.popup_evidence(words):   # update 65: 20 (alerts can come in long runs), was 4
                # a pop-up that shows up late (the payor Warning can take several seconds): Enter on it
                late += 1
                cleared, where = self.clear_popups({**step, "quiet_checks": 1})
                if cleared:
                    say(f"    closed {cleared} late pop-up(s) while the note was opening")
                next_enter = max(next_enter, time.time() + every)
                if getattr(self, "blocked_seen", False):
                    return "blocked"
                continue
            now = time.time()
            if self.in_note(words):
                # a note is showing but not with this patient's heading: never press Enter inside a note
                if now - start >= timeout:
                    self.detail("a note was showing, but its heading never matched this patient")
                    return "timeout"
            elif self.open_enters < retries:
                if now >= next_enter:
                    send_keys("{ENTER}")
                    self.open_enters += 1
                    last_enter = now
                    next_enter = now + every
                    say(f"    the note isn't up yet: pressed Enter ({self.open_enters} of {retries})")
                    self.detail(f"note not up after {now - start:.0f}s, pressed Enter {self.open_enters} of {retries}. "
                                f"Screen: {self.landmarks(words)}")
                    time.sleep(1.0)
                    continue
            elif now - (last_enter or start) >= final:
                self.detail(f"note still not up after {retries} Enter presses ({now - start:.0f}s). "
                            f"Screen: {self.landmarks(words)}")
                return "blocked" if getattr(self, "blocked_seen", False) else "timeout"
            time.sleep(1.0)

    def note_is_open(self, step, timeout):
        """True once a note heading such as 'Daily Note for Donna Revis' shows this patient."""
        rx = self.patient_rx()
        line_rx = step.get("opened_text", r"note\s+for|visit:")
        end = time.time() + timeout
        while True:
            self.failsafe()
            lines = [" ".join(w["text"] for w in ws) for ws in screen_lines(self.screen_words())]
            if self.note_open_for_patient(lines, rx, line_rx):
                return True
            if time.time() >= end:
                return False
            time.sleep(1.0)

    def sign_off_tab(self, words):
        """The dashboard tab labelled like '(14) Sign ...'. Only a tab with a count in brackets,
        in the same row as other dashboard tabs, ever counts, never a Sign button. If its label
        can't be read, it is the tab between 'Service Tick...' and 'Case Load'."""
        row = find_phrases(words, r"Case\s+Load|Open\s+Tas|Closed\s+Tasks|RTConnect|Visit\s+Summ|"
                                  r"Service\s+Tick|Provider\s+Vi|End\s+of\s+Day")
        tabs = [t for t in find_phrases(words, r"\(\s*\d+\s*\)\s*Sign")
                if any(abs(t["cy"] - r["cy"]) < t["h"] for r in row)]
        if tabs:
            return min(tabs, key=lambda b: b["cy"])
        left = find_phrases(words, r"Service\s+Tick")
        right = find_phrases(words, r"Case\s+Load")
        pairs = [(l, r) for l in left for r in right if abs(l["cy"] - r["cy"]) < l["h"] and r["left"] > l["right"]]
        if pairs:
            l, r = min(pairs, key=lambda pr: pr[1]["left"] - pr[0]["right"])
            x = (l["right"] + r["left"]) / 2
            return {"cx": x, "cy": (l["cy"] + r["cy"]) / 2, "h": l["h"], "text": "(sign-off tab)"}
        return None

    MESSAGE_RX = BLOCK_RX + r"|locked\s+by|cannot\s+be\s+opened|unable\s+to\s+open"

    ABANDON_RX = r"abandon|discard\s+(your\s+)?changes|lose\s+(your\s+)?changes"

    def answer_abandon(self, words):
        """Raintree asks whether to abandon changes. After a finished note we saved, so this means
        the save didn't take: answer No, save again, and only then let it go (and flag the note)."""
        from pywinauto.keyboard import send_keys
        if self.edited and not getattr(self, "save_retried", False):
            self.save_retried = True
            send_keys("%n")  # No: keep the changes
            time.sleep(1.0)
            saves = [b for b in find_phrases(self.screen_words(), r"\bSave\b")]
            if saves:
                b = max(saves, key=lambda b: (b["cy"], -b["cx"]))
                self.pg.click(int(b["cx"]), int(b["cy"]))
                time.sleep(2.0)
            return "tried saving again"
        send_keys("%y")  # Yes: abandon
        time.sleep(1.0)
        if self.edited:
            self.warnings.append("Raintree asked to abandon changes even after saving. Check this note.")
        return "abandoned"

    NOTE_TABS = r"\b(Histories|Subjective|Objective|Activities|Assessment|Goals|Charges|Tracking)\b"

    def in_note(self, words):
        """A note is open if its title or its row of tabs is on screen."""
        if find_phrases(words, r"\bNote\s+for\b"):
            return True
        tabs = find_phrases(words, self.NOTE_TABS)
        return any(sum(abs(t["cy"] - u["cy"]) < t["h"] for u in tabs) >= 3 for t in tabs)

    def ensure_note_visible(self):
        """True once the note (its title or row of tabs) is on screen, scrolling the page up if it had been scrolled down.
        False if this is the dashboard (no note is open)."""
        words = self.screen_words()
        for _ in range(5):
            if self.in_note(words):
                return True
            if find_phrases(words, r"Dashboard\s+for|Draft\s+Clinical\s+Documents"):
                return False
            if not self.scroll_page(15):
                break
            words = self.screen_words()
        return self.in_note(words)

    def toolbar_save(self, words):
        """The Save in the top toolbar: above the note's title and its Patient / Record Information
        boxes, so never the Save under Load Template or any other Save inside the page."""
        marks = find_phrases(words, r"\bNote\s+for\b|Patient\s+Information|Record\s+Information")
        if not marks:
            return None
        title_top = min(t["top"] for t in marks)
        saves = [b for b in find_phrases(words, r"\bSave\b") if b["bottom"] < title_top
                 and not re.search(r"exit", b["text"], re.I)]
        return min(saves, key=lambda b: (b["cy"], b["cx"])) if saves else None

    def save_and_exit(self, step):
        """Esc, then Save in the message that pops up, then Save and Exit on the next screen.
        If no message appears, the toolbar Save is used instead."""
        from pywinauto.keyboard import send_keys
        exit_rx = r"Save\s*(and|&)\s*Exit"
        if not self.ensure_note_visible():
            if find_phrases(self.screen_words(), r"Dashboard\s+for|Draft\s+Clinical\s+Documents"):
                return "not in a note; nothing to save"
            say("    (could not see the note's title or tabs; trying to save anyway)")
        before = self.screen_words()
        if step.get("use_keys", True):
            # Raintree's own shortcuts: Ctrl+S opens the save page, F10 is Save and Exit
            send_keys("^s")
            time.sleep(step.get("save_page_wait", 2.0))
            words = self.screen_words()
            if not self.in_note(words) or find_phrases(words, exit_rx):
                send_keys("{F10}")
                end_at = time.time() + step.get("exit_wait", 8)
                while time.time() < end_at:
                    self.failsafe()
                    time.sleep(0.8)
                    words = self.screen_words()
                    if find_phrases(words, r"Dashboard\s+for|Draft\s+Clinical\s+Documents"):
                        return "saved (Ctrl+S, then F10 Save and Exit)"
                ex = find_phrases(words, exit_rx)  # F10 didn't take: click Save and Exit instead
                if ex:
                    b = min(ex, key=lambda b: b["cy"])
                    self.pg.click(int(b["cx"]), int(b["cy"]))
                    time.sleep(2.0)
                    return "saved (Ctrl+S, then Save and Exit)"
                return "saved with Ctrl+S; F10 didn't leave the save page"
            say("    (Ctrl+S didn't open the save page; using Esc and the Save message instead)")
            before = words
        old = [(round(b["cx"] / 20), round(b["cy"] / 20)) for b in find_phrases(before, r"\bSave\b")]
        send_keys("{ESC}")
        how = None
        end_at = time.time() + step.get("wait_for", 5)
        while time.time() < end_at and not how:
            self.failsafe()
            time.sleep(0.6)
            words = self.screen_words()
            if find_phrases(words, exit_rx):
                how = "message"
                break
            new = [b for b in find_phrases(words, r"\bSave\b") if not re.search(r"exit", b["text"], re.I)
                   and (round(b["cx"] / 20), round(b["cy"] / 20)) not in old]
            if new:  # the Save button in the message that just popped up
                wl, wt, ww, wh = self.window_region()
                b = min(new, key=lambda b: (b["cx"] - (wl + ww / 2)) ** 2 + (b["cy"] - (wt + wh / 2)) ** 2)
                self.pg.click(int(b["cx"]), int(b["cy"]))
                how = "message"
                break
            if find_phrases(words, r"Dashboard\s+for|Draft\s+Clinical\s+Documents"):
                return "Raintree closed the note without asking (nothing unsaved)"
        if not how:  # no message: use the toolbar Save
            tb = self.toolbar_save(self.screen_words())
            if not tb:
                raise StepError("Could not find a way to save: no message after Esc and no toolbar Save.")
            self.pg.click(int(tb["cx"]), int(tb["cy"]))
            how = "toolbar"
        end_at = time.time() + step.get("exit_wait", 8)
        while time.time() < end_at:
            self.failsafe()
            time.sleep(0.8)
            words = self.screen_words()
            ex = find_phrases(words, exit_rx)
            if ex:
                b = min(ex, key=lambda b: b["cy"])
                self.pg.click(int(b["cx"]), int(b["cy"]))
                time.sleep(2.0)
                return f"saved (Save in the {how}, then Save and Exit)"
            if find_phrases(words, r"Dashboard\s+for|Draft\s+Clinical\s+Documents"):
                return f"saved (Save in the {how})"
        return f"clicked Save in the {how}; no Save and Exit screen appeared"

    SAVE_PAGE_RX = r"Save\s*(and|&)\s*(Exit|Return)"
    RETURN_RX = r"Save\s*(and|&)\s*Return(\s*to\s*Note)?"
    # the button "Save" (capital S, so not the word in "want to save changes"), not "Save and Exit" / "Don't Save"
    PLAIN_SAVE_RX = re.compile(r"(?<!Don't\s)(?<!Dont\s)\b(?:Save|SAVE)\b(?!\s*(?:and|&))")
    SAVE_ASK_RX = r"save\s+(your\s+)?changes|want\s+to\s+save"

    def open_save_page(self, step):
        """Get to Raintree's save page. Ctrl+S first; if that doesn't open it, Esc and the Save in the
        message that pops up; if there is no message, the Save in the top toolbar.
        Returns how it got there, or None if Raintree simply closed the note (nothing was unsaved)."""
        from pywinauto.keyboard import send_keys
        if step.get("use_keys", True):
            send_keys("^s")
            time.sleep(step.get("save_page_wait", 2.0))
            words = self.screen_words()
            if find_phrases(words, self.SAVE_PAGE_RX):
                return "Ctrl+S"
            say("    (Ctrl+S didn't open the save page; using Esc and the Save message instead)")
        before = self.screen_words()
        old = [(round(b["cx"] / 20), round(b["cy"] / 20)) for b in find_phrases(before, self.PLAIN_SAVE_RX)]
        send_keys("{ESC}")
        how = None
        end_at = time.time() + step.get("wait_for", 5)
        while time.time() < end_at and not how:
            self.failsafe()
            time.sleep(0.6)
            words = self.screen_words()
            if find_phrases(words, self.SAVE_PAGE_RX):
                return "Esc"
            new = [b for b in find_phrases(words, self.PLAIN_SAVE_RX)
                   if (round(b["cx"] / 20), round(b["cy"] / 20)) not in old]
            if new:  # the Save button in the message that just popped up
                b = max(new, key=lambda b: (b["cy"], -b["cx"]))  # buttons sit under the question: lowest, leftmost
                self.pg.click(int(b["cx"]), int(b["cy"]))
                how = "the Save message"
                break
            if find_phrases(words, r"Dashboard\s+for|Draft\s+Clinical\s+Documents"):
                return None
        if not how:
            tb = self.toolbar_save(self.screen_words())
            if not tb:
                raise StepError("Could not find a way to save: no message after Esc and no toolbar Save.")
            self.pg.click(int(tb["cx"]), int(tb["cy"]))
            how = "the toolbar Save"
        end_at = time.time() + step.get("exit_wait", 8)
        while time.time() < end_at:
            self.failsafe()
            time.sleep(0.8)
            if find_phrases(self.screen_words(), self.SAVE_PAGE_RX):
                return how
        raise StepError("The save page did not open.")

    def save_and_return(self, step):
        """Save the note and stay in it: open the save page, click Save, then Save and Return to Note.
        If the Return button can't be found, Save and Exit is used instead so nothing is left unsaved
        (set "fallback_exit": false to stop with a message instead)."""
        from pywinauto.keyboard import send_keys
        if not self.ensure_note_visible():
            if find_phrases(self.screen_words(), r"Dashboard\s+for|Draft\s+Clinical\s+Documents"):
                return "not in a note; nothing to save"
            say("    (could not see the note's title or tabs; trying to save anyway)")
        how = self.open_save_page(step)
        if how is None:
            return "Raintree closed the note without asking (nothing unsaved)"
        say(f"    save page opened ({how})")
        words = self.screen_words()
        dash_rx = r"Dashboard\s+for|Draft\s+Clinical\s+Documents"

        def back_in_note(w):  # off the save page and not on the dashboard (the page may be scrolled, so the title can be out of view)
            return not find_phrases(w, self.SAVE_PAGE_RX) and not find_phrases(w, dash_rx)
        plain = find_phrases(words, self.PLAIN_SAVE_RX)
        if plain:  # the page's own Save button (never the toolbar Save, which sits above the page)
            b = max(plain, key=lambda b: b["cy"])  # the lowest Save: the page's own, not the toolbar one at the top
            self.pg.click(int(b["cx"]), int(b["cy"]))
            say("    clicked Save")
            time.sleep(step.get("save_wait", 2.0))
        end_at = time.time() + step.get("return_wait", 8)
        returned = False
        while time.time() < end_at:
            self.failsafe()
            words = self.screen_words()
            ret = find_phrases(words, self.RETURN_RX)
            if ret:
                b = min(ret, key=lambda b: b["cy"])
                self.pg.click(int(b["cx"]), int(b["cy"]))
                say("    clicked Save and Return to Note")
                time.sleep(2.0)
                words = self.screen_words()
                if back_in_note(words):
                    returned = True
                    break
                continue
            if back_in_note(words):
                returned = True  # Save itself already went back to the note
                break
            time.sleep(0.8)
        if returned:
            return f"saved ({how}, Save, then Save and Return to Note)"
        seen = sorted({b["text"] for b in find_phrases(self.screen_words(), r"Save[^\n]{0,40}")})
        say(f"    Save and Return to Note was not found; the screen showed: {', '.join(seen) or 'no Save buttons'}")
        if step.get("fallback_exit", True):
            send_keys("{F10}")
            time.sleep(2.0)
            words = self.screen_words()
            ex = find_phrases(words, r"Save\s*(and|&)\s*Exit")
            if ex:
                b = min(ex, key=lambda b: b["cy"])
                self.pg.click(int(b["cx"]), int(b["cy"]))
                time.sleep(2.0)
            self.warnings.append(f"Save and Return to Note was not found (the screen showed: {', '.join(seen) or 'no Save buttons'}), "
                                 "so Save and Exit was used. Check this note.")
            return "saved with Save and Exit (the Save and Return to Note button was not found)"
        raise StepError(f"Saved, but the Save and Return to Note button was not found (the screen showed: {', '.join(seen) or 'no Save buttons'}).")

    def go_to_drafts(self, step=None):
        """Reset to the dashboard's sign-off tab (Draft Clinical Documents). From a note, Esc goes back
        to the dashboard (answering an 'abandon changes?' question); then the '(nn) Sign ...' tab."""
        from pywinauto.keyboard import send_keys
        step = step or {}
        drafts_rx = step.get("drafts_text", r"Draft\s+Clinical\s+Documents")
        ok_rx = re.compile(r"^\s*OK\s*$")
        escapes = 0
        pressed = 0
        enters = 0
        alert_n = 0
        for attempt in range(40):
            self.failsafe()
            words = self.screen_words()
            front = self.raintree_popup_in_front()
            if front or self.warning_box(words) or find_phrases(words, self.POPUP_WORDS):
                # update 68 (your rule): any message over the dashboard (payor Warning, "Alert For ... Clinical
                # Concern", anything): Enter 5 times, then Esc 2 times
                alert_n += 1
                key = alert_key(alert_n)
                if key is not None:
                    if front:
                        try:
                            from pywinauto import Desktop
                            Desktop(backend="win32").window(handle=front[0]).set_focus()
                        except Exception:
                            pass
                    send_keys(key)
                    how = ("Enter" if key == "{ENTER}" else "Esc") + f" ({alert_n})"
                    say(f"    a Raintree message was showing ({how})")
                    self.detail(f"message over the dashboard ({self.popup_kind(words)}): {how}")
                    pressed = max(pressed, 1)
                    time.sleep(1.5)  # Enter on some messages goes on to open a note: let it, then leave it
                    continue
                say("    A Raintree message would not close (Enter 5x and Esc 2x, twice). Close it by hand.")
                self.detail(f"message over the dashboard would not close: {self.landmarks(words)}")
                self.save_failure_shot("message would not close") if hasattr(self, "save_failure_shot") else None
                return False
            if find_phrases(words, drafts_rx) or fuzzy_phrases(words, "Draft Clinical Documents"):
                if pressed:  # make sure no note opened behind the message we just closed
                    pressed = 0
                    time.sleep(1.5)
                    continue
                return True
            if find_phrases(words, self.ABANDON_RX):
                say(f"    Raintree asked to abandon changes: {self.answer_abandon(words)}")
                continue
            if find_phrases(words, self.SAVE_ASK_RX):  # "Do you want to save changes?": Save (never Don't Save)
                saves = find_phrases(words, self.PLAIN_SAVE_RX) or find_phrases(words, r"^\s*Yes\s*$")
                if saves:
                    b = max(saves, key=lambda b: (b["cy"], -b["cx"]))  # buttons sit under the question: lowest, leftmost
                    self.pg.click(int(b["cx"]), int(b["cy"]))
                else:
                    send_keys("{ENTER}")
                time.sleep(1.5)
                continue
            oks = find_phrases(words, ok_rx)
            if oks:
                b = min(oks, key=lambda b: b["cy"])
                self.pg.click(int(b["cx"]), int(b["cy"]))
                time.sleep(1.0)
                continue
            if find_phrases(words, step.get("message_text", self.MESSAGE_RX)):
                send_keys("{ENTER}")
                time.sleep(1.0)
                continue
            if find_phrases(words, r"Dashboard\s+for"):  # on the dashboard: never press Esc here
                tab = self.sign_off_tab(words)
                if tab:
                    self.pg.click(int(tab["cx"]), int(tab["cy"]))
                    time.sleep(2.0)
                elif enters < 15:
                    # update 67 (your rule): the dashboard is there but its tabs and list can't be seen: something
                    # is in front of them. Enter until they show.
                    enters += 1
                    send_keys("{ENTER}")
                    self.detail(f"dashboard showing but its tabs are hidden: Enter ({enters}). "
                                f"Screen: {self.landmarks(words)}")
                    time.sleep(1.5)
                else:
                    time.sleep(1.0)
                continue
            if escapes < 3:  # in a note or elsewhere: Esc goes back to the dashboard
                send_keys("{ESC}")
                escapes += 1
                time.sleep(1.5)
                continue
            buttons = find_phrases(words, r"\bDashboard\b(?!\s+for)") or fuzzy_phrases(words, "Dashboard")
            if buttons:
                b = min(buttons, key=lambda b: b["cy"])
                self.pg.click(int(b["cx"]), int(b["cy"]))
                time.sleep(2.5)
        words = self.screen_words()
        return bool(find_phrases(words, drafts_rx) or fuzzy_phrases(words, "Draft Clinical Documents"))

    # update 67: Raintree's left menu (Main: Dashboard, Schedule, Patient, Reports ...) sometimes stays open after a
    # note opens. The note is then pushed right and down and cut off (Questionnaires, Foto and Reason are out of
    # reach), and on 12-08 every note sat that way for minutes until you clicked into it. A click on the note's own
    # title closes the menu, as your click did.
    NAV_RX = r"^(Main|Dashb\w*|Schedu\w*|Reports?\w*|Utilities|Creden\w*|Tables|Videos|Connec\w*|Follow\W*\w*|Shado\w*)$"

    def nav_open(self, words, region):
        l, t, w, h = region
        left = [x for x in words if x["cx"] < l + 0.13 * w and re.match(self.NAV_RX, x["text"].strip(), re.I)]
        return len({re.sub(r"\W", "", x["text"].lower())[:5] for x in left}) >= 3

    def settle_layout(self):
        try:
            region = self.window_region()
            words = self.screen_words(region)
        except Exception:
            return False
        l, t, w, h = region
        titles = [b for b in find_phrases(words, r"\bNote\s+for\b") if b["cy"] < t + 0.25 * h]   # the title, up top
        if not titles or not self.nav_open(words, region) or find_phrases(words, self.POPUP_WORDS):
            return False   # (never with a message showing: its text can say "note for" too)
        for k in range(3):
            title = min([b for b in find_phrases(words, r"\bNote\s+for\b") if b["cy"] < t + 0.25 * h] or titles,
                        key=lambda b: b["cy"])
            # the words "Note for" in the title (never the round back-arrow just left of it)
            self.pg.click(int(title["cx"]), int(title["cy"]))
            time.sleep(1.5)
            words = self.screen_words(region)
            if not self.nav_open(words, region):
                self.detail(f"Raintree's left menu was open over the note: clicked the note title ({k + 1}x), menu closed")
                say("    (Raintree's left menu was open over the note: closed it)")
                return True
        self.detail("Raintree's left menu stayed open over the note, even after clicking the note title 3 times")
        return False

    def back_to_dashboard(self, step):
        return self.go_to_drafts(step)

    def grid_page(self, step):
        """Read the Activities grid. Rows are found from the Prev column itself: every
        spot with writing in it is a row done last visit."""
        import numpy as np
        words = self.screen_words()
        prev_rx = re.compile(step.get("prev_header", r"^prev"), re.I)
        done_rx = re.compile(step.get("done_header", r"^don"), re.I)
        cols_rx = re.compile(r"^(sets|reps|weight|time|cpt|sp\W*|status)$", re.I)
        best = None
        for w in words:
            if not prev_rx.match(w["text"]):
                continue
            line = [x for x in words if abs(x["cy"] - w["cy"]) < 0.7 * w["h"]]
            score = 2 * any(done_rx.match(x["text"]) for x in line) + sum(bool(cols_rx.match(x["text"])) for x in line)
            if score and (best is None or score > best[0]):
                best = (score, w, line)
        uia = self.uia_grid_headers(step) if step.get("uia", True) else None
        if uia:  # exact header positions from accessibility
            up, ud = uia
            h = best[1]["h"] if best else max(8.0, (up["bottom"] - up["top"]) * 0.55)
            prev = {**up, "h": h}
            done = {**ud, "h": h}
            head = {"left": min(up["left"], ud["left"]), "right": max(up["right"], ud["right"]),
                    "top": min(up["top"], ud["top"]), "bottom": max(up["bottom"], ud["bottom"]),
                    "cx": (up["cx"] + ud["cx"]) / 2, "cy": (up["cy"] + ud["cy"]) / 2, "h": h}
        else:
            if not best:
                raise StepError("Could not find the Activities list (no Prev / Done column headings on screen).")
            _, prev, on_head = best
            head = box_of(on_head)
            h = prev["h"]
            done = next((w for w in on_head if done_rx.match(w["text"])), None)
        pw = prev["right"] - prev["left"]
        done_cx = done["cx"] if done else prev["left"] - 0.8 * h - pw / 2
        cell_w = max(pw, 2.2 * h)

        # scan straight down the Prev column
        wl, wt, ww, wh = self.window_region()
        top = int(head["bottom"] + 0.4 * h)
        bottom = int(min(wt + wh - 2, head["bottom"] + 60 * h))
        # the list ends above 'Activity Comments' / 'Total Time' / 'Print Activities'
        ends = [b for b in find_phrases(words, r"Activity\s+Comments|Total\s+Time|Print\s+Activities")
                if b["top"] > head["bottom"] + 2 * h]
        list_end_known = bool(ends)
        if ends:
            bottom = min(bottom, int(min(b["top"] for b in ends) - 1.0 * h))
        strip = np.array(self.shot((int(prev["cx"] - cell_w / 2), top, int(cell_w), bottom - top)).convert("L")).astype(float)
        row_std = strip.std(axis=1)
        row_med = np.median(strip, axis=1)
        band = float(np.median(row_med[: max(3, int(2 * h))]))  # the column's own background color
        # colored rows (selected, code rows) are not the end of the list; only stop on a long
        # stretch of something else, and not at all when the real end of the list was found
        limit = len(row_std) + 1 if list_end_known else int(12 * h)
        blobs, cur, off_band = [], [], 0
        for y in range(len(row_std)):
            texty = row_std[y] > step.get("text_contrast", 12)
            if texty:
                cur.append(y)
                off_band = 0
                continue
            if cur:
                blobs.append(cur)
                cur = []
            off_band = off_band + 1 if abs(row_med[y] - band) > 25 else 0
            if off_band >= limit:  # left the column: end of the list
                break
        if cur:
            blobs.append(cur)
        rows = []
        for b in blobs:
            bh = b[-1] - b[0] + 1
            if not 0.4 * h <= bh <= 2.2 * h:
                continue
            y = top + (b[0] + b[-1]) / 2
            line = sorted((w for w in words if abs(w["cy"] - y) < 0.6 * h and w["right"] < done_cx - cell_w),
                          key=lambda w: w["left"])
            name = " ".join(w["text"] for w in line)[:60] or f"(row at {round(y)})"
            rows.append({"y": y, "name": name, "done": self.has_content(done_cx, y, 0.8 * cell_w, 1.1 * h)})
        import hashlib
        names = tuple(sorted(w["text"] for w in words
                             if w["cy"] > head["bottom"] + 0.3 * h and w["right"] < done_cx - cell_w
                             and w["cy"] < top + len(row_std)))
        sig = (hashlib.md5(strip.astype("uint8").tobytes()).hexdigest(), names)
        import statistics
        line_ys = sorted(ws[0]["cy"] for ws in screen_lines(
            [w for w in words if w["cy"] > head["bottom"] + 0.3 * h and w["right"] < done_cx - cell_w]))
        gaps = [b - a for a, b in zip(line_ys, line_ys[1:]) if 0.9 * h < b - a < 4 * h]
        pitch = statistics.median(gaps) if len(gaps) >= 3 else None
        return {"h": h, "done_cx": done_cx, "prev_cx": prev["cx"], "cell_w": cell_w, "rows": rows, "sig": sig,
                "pitch": pitch,
                "scroll_at": (done_cx - 8 * h,
                              (rows[0]["y"] + rows[-1]["y"]) / 2 if rows
                              else top + min(len(row_std), int(8 * h)) / 2)}

    def advance_grid(self, g, step):
        """Scroll the list down. Returns the new page, or None when it no longer moves."""
        x, y = g["scroll_at"]
        self.wheel(x, y, step.get("scroll_notches", -3))
        time.sleep(0.7)
        g2 = self.grid_page(step)
        return g2 if g2["sig"] != g["sig"] else None

    def select_done_cells(self, g, rows, step):
        """Select the Done cells of `rows`: click the first, Ctrl+click the others; where rows sit
        directly next to each other (one row height apart), Shift+click the last of the block."""
        rows = sorted(rows, key=lambda r: r["y"])
        pitch = g.get("pitch")
        blocks, cur = [], [rows[0]]
        for r in rows[1:]:
            gap = r["y"] - cur[-1]["y"]
            if step.get("use_shift", True) and pitch and abs(gap - pitch) < 0.25 * pitch:
                cur.append(r)
            else:
                blocks.append(cur)
                cur = [r]
        blocks.append(cur)
        x = g["done_cx"]
        for k, b in enumerate(blocks):
            self.failsafe()
            if k == 0:
                self.pg.click(x, b[0]["y"])          # a plain click starts a fresh selection
            else:
                self.pg.keyDown("ctrl")
                self.pg.click(x, b[0]["y"])
                self.pg.keyUp("ctrl")
            time.sleep(0.25)
            if len(b) > 1:                           # the block of neighbours: Shift+click its last row
                if k > 0:
                    self.pg.keyDown("ctrl")
                self.pg.keyDown("shift")
                self.pg.click(x, b[-1]["y"])
                self.pg.keyUp("shift")
                if k > 0:
                    self.pg.keyUp("ctrl")
                time.sleep(0.25)
        return f"{len(rows)} row(s) in {len(blocks)} click group(s)"

    def done_keyboard_walk(self, n, step):
        """Click once on the first Done cell that needs a Yes, then move only with Down (and Up to
        double-check), pressing Enter where Prev = Yes and Done is empty. The selected row is found
        after every key by its highlight. Returns a message, or None if the walk isn't possible."""
        import numpy as np
        from pywinauto.keyboard import send_keys

        def try_grid():
            try:
                return self.grid_page(step)
            except StepError:
                return None
        g = self.find_with_scroll(try_grid, step)
        if g is None or not g["rows"]:
            return None
        for _ in range(10):  # start at the top of the list
            self.wheel(*g["scroll_at"], 15)
            time.sleep(0.5)
            g2 = self.grid_page(step)
            if g2["sig"] == g["sig"]:
                break
            g = g2
        if not g["rows"]:
            return None
        h, cw, dx, px = g["h"], g["cell_w"], g["done_cx"], g["prev_cx"]
        ref_x = dx - step.get("ref_cells_left", 2.3) * cw  # a neighbouring column on the same row
        wl, wt, ww, wh = self.window_region()
        top = int(max(wt, g["rows"][0]["y"] - 4 * h))
        bot = int(wt + wh - 2)

        def color_at(x, y):
            a = np.array(self.shot((int(x) - 2, int(y) - 2, 5, 5)).convert("RGB")).reshape(-1, 3)
            return np.median(a, axis=0)

        def find_selected(sel, near):
            col = np.median(np.array(self.shot((int(ref_x) - 2, top, 5, bot - top)).convert("RGB")).astype(int), axis=1)
            mask = np.abs(col - sel).max(axis=1) < step.get("highlight_tolerance", 28)
            runs, start = [], None
            for i, m in enumerate(list(mask) + [False]):
                if m and start is None:
                    start = i
                elif not m and start is not None:
                    if i - start >= 0.6 * h:
                        runs.append(top + (start + i) / 2)
                    start = None
            return min(runs, key=lambda y: abs(y - near)) if runs else None

        prev_on = lambda y: self.has_content(px, y, 0.8 * cw, 1.1 * h)
        done_on = lambda y: self.has_content(dx, y, 0.8 * cw, 1.1 * h)
        prev_sig = lambda: np.array(self.shot((int(px - cw / 2), top, int(cw), bot - top)).convert("L")).tobytes()

        first = next((r for r in g["rows"] if not r["done"]), g["rows"][0])
        others = [r for r in g["rows"] if abs(r["y"] - first["y"]) > 1.5 * h][:2]
        before = [color_at(ref_x, r["y"]) for r in others]
        self.edited = True
        self.pg.click(dx, first["y"])  # the one click
        time.sleep(0.6)
        sel = color_at(ref_x, first["y"])
        if not before or min(np.abs(sel - b).max() for b in before) < 40:
            say("    (couldn't see which row is selected; marking each cell with click + Enter instead)")
            return None
        marked, failed, y = 0, [], first["y"]
        for direction in ("{DOWN}", "{UP}"):
            for _ in range(step.get("max_rows", 300)):
                self.failsafe()
                if prev_on(y) and not done_on(y):
                    send_keys("{ENTER}")
                    time.sleep(step.get("settle", 1.0))
                    if done_on(y):
                        marked += 1
                    else:
                        y2 = find_selected(sel, y)
                        if y2 is not None and abs(y2 - y) > 0.5 * h:
                            marked += 1  # Enter also moved the selection down
                            y = y2
                            continue
                        failed.append(round(y))
                sig = prev_sig()
                send_keys(direction)
                time.sleep(0.35)
                y2 = find_selected(sel, y)
                if y2 is None:
                    say("    (lost track of the selected row; finishing with click + Enter)")
                    return None
                if abs(y2 - y) < 0.4 * h and prev_sig() == sig:
                    break  # the list stopped moving: bottom (or top) reached
                y = y2
        if failed:
            raise StepError(f"marked {marked} Done, but {len(failed)} row(s) did not show Yes after Enter")
        return f"marked {marked} Done (one click, then Down/Enter to the bottom, Up to double-check)"

    def done_from_previous(self, n, step):
        """Done = Yes wherever Previous = Yes. Works down the whole list, then goes back to the top
        and checks again, until a complete pass finds nothing left (up to max_passes)."""
        if self.mode == "dry":
            return self.done_one_pass(n, step, dry=True)
        if self.skip_rx and self.mode == "run":
            say("    (skip list on: marking row by row, so skipped rows can be told apart by name)")
        if step.get("keyboard_walk", True) and self.mode == "run" and not self.skip_rx:
            res = self.done_keyboard_walk(n, step)
            if res is not None:
                return res
            # otherwise: the page-by-page method below (click + Enter on each cell, then re-check)
        total, notes = 0, []
        for k in range(step.get("max_passes", 3)):
            marked, failed = self.done_one_pass(n, step)
            total += marked
            if failed:
                notes = failed
            # always go back to the top and check at least once more (min_passes, default 2)
            if marked == 0 and not failed and k + 1 >= step.get("min_passes", 2):
                return f"marked {total} Done; a final pass from the top found nothing missed"
        if notes:
            raise StepError(f"marked {total} Done, but these did not show Yes: {', '.join(notes)}")
        return f"marked {total} Done (checked {step.get('max_passes', 3)} times from the top)"

    def mark_done(self, x, y, step):
        """Mark one Done cell: click it once to select it, then Enter (Raintree's own key for Yes).
        With enter_marks off, the old double-click is used instead."""
        if step.get("enter_marks", True):
            from pywinauto.keyboard import send_keys
            self.pg.click(int(x), int(y))
            time.sleep(0.3)
            send_keys("{ENTER}")
        else:
            self.pg.doubleClick(int(x), int(y))

    def done_one_pass(self, n, step, dry=False):
        """One trip from the top of the list to the bottom. Returns (marked, failed) or, dry, a message."""
        marked, failed, seen = 0, [], set()

        def try_grid():
            try:
                return self.grid_page(step)
            except StepError:
                return None
        g = self.find_with_scroll(try_grid, step)
        if g is None:
            raise StepError("Could not find the Activities list (no Prev / Done headings), even after scrolling.")
        for _ in range(10):  # back to the top
            self.wheel(*g["scroll_at"], 15)
            time.sleep(0.5)
            g2 = self.grid_page(step)
            if g2["sig"] == g["sig"]:
                break
            g = g2
        for page in range(step.get("max_pages", 30)):
            self.failsafe()
            todo = [r for r in g["rows"] if not r["done"]]
            if self.skip_rx:  # rows named in the patient's skip list are left exactly as they are
                self.skip_seen.update(r["name"] for r in g["rows"] if self.skip_rx.search(r["name"]))
                todo = [r for r in todo if not self.skip_rx.search(r["name"])]
            if dry:
                for r in todo:
                    if r["name"] not in seen:
                        self.pg.moveTo(g["done_cx"], r["y"], duration=0.2)
                        seen.add(r["name"])
            elif todo:
                if self.mode == "step" or step.get("confirm_list", False):
                    keep = set(review_list([r["name"] for r in todo], "Mark these as Done today?"))
                    todo = [r for r in todo if r["name"] in keep]
                if step.get("batch_select", True) and len(todo) > 1:
                    from pywinauto.keyboard import send_keys
                    self.edited = True
                    how = self.select_done_cells(g, todo, step)
                    send_keys("{ENTER}")  # one Enter marks every selected row Yes
                    time.sleep(max(step.get("settle", 1.0), 0.3 * len(todo)))
                    g = self.grid_page(step)
                    left = []
                    for r in todo:
                        if any(x["done"] and abs(x["y"] - r["y"]) < 0.6 * g["h"] for x in g["rows"]):
                            marked += 1
                        else:
                            left.append(r)
                    say(f"    selected {how}, Enter marked {len(todo) - len(left)}")
                    todo = left
                for r in todo:
                    self.failsafe()
                    self.edited = True
                    self.mark_done(g["done_cx"], r["y"], step)
                    time.sleep(step.get("settle", 0.5))
                g = self.grid_page(step)
                missed = []
                for r in todo:
                    ok = any(x["done"] and abs(x["y"] - r["y"]) < 0.6 * g["h"] for x in g["rows"])
                    if ok:
                        marked += 1
                    else:
                        missed.append(r)
                if missed and step.get("enter_marks", True):
                    for r in missed:  # Enter didn't take on these rows: try the old double-click once
                        self.failsafe()
                        self.pg.doubleClick(g["done_cx"], r["y"])
                        time.sleep(step.get("settle", 0.5))
                    g = self.grid_page(step)
                for r in missed:
                    ok = any(x["done"] and abs(x["y"] - r["y"]) < 0.6 * g["h"] for x in g["rows"])
                    if ok:
                        marked += 1
                    else:
                        failed.append(r["name"])
            nxt = self.advance_grid(g, step)
            if nxt is None:
                break
            g = nxt
        if dry:
            say("    Would mark Done: " + (", ".join(sorted(seen)) or "nothing"))
            return f"would mark {len(seen)} Done after scrolling {page + 1} screen(s)"
        return marked, failed

    def read_field(self, el):
        try:
            label = (el.element_info.name or "").strip()
        except Exception:
            label = ""
        for get in (lambda: el.get_value(), lambda: el.iface_value.CurrentValue,
                    lambda: el.iface_text.DocumentRange.GetText(-1),
                    lambda: "\n".join(el.texts()), lambda: el.window_text()):
            try:
                t = get()
                if t and t.strip() and t.strip() != label:  # the label is not the note text
                    return t
            except Exception:
                continue
        import pyperclip
        from pywinauto.keyboard import send_keys
        self.el_click(el)
        pyperclip.copy("")
        send_keys("^a^c")
        time.sleep(0.3)
        return pyperclip.paste()

    # ---- Done column on the Activities list
    def grid_for(self, step, timeout):
        return self.find(step["grid"], timeout) if step.get("grid") else self.win.wrapper_object()

    def grid_headers(self, grid):
        out = []
        for el in grid.descendants():
            try:
                if el.element_info.control_type == "HeaderItem":
                    out.append(((el.element_info.name or "").strip(), el.rectangle()))
            except Exception:
                continue
        return out

    def uia_page(self, step, grid):
        """Rows visible now: [{'name', 'box', 'state'}]. None if no Done header."""
        headers = self.grid_headers(grid)
        done_rx = re.compile(step.get("done_header", r"^\s*done\s*$"), re.I)
        name_rx = re.compile(step.get("name_header", r"activit|exercise|description|name"), re.I)
        done_h = next((r for t, r in headers if done_rx.search(t)), None)
        if done_h is None:
            return None
        name_h = next((r for t, r in headers if name_rx.search(t)), None)
        filt = step.get("only_if_filled")
        filt_h = next((r for t, r in headers if re.search(filt, t, re.I)), None) if filt else None
        prev = step.get("previous_header")
        prev_h = next((r for t, r in headers if re.search(prev, t, re.I)), None) if prev else None
        if prev and prev_h is None:
            raise StepError(f"No column header matching {prev!r} was found on the Activities list.")

        def under(parts, h, row_r):
            res = []
            for el in parts:
                try:
                    r = el.rectangle()
                except Exception:
                    continue
                cx, cy = (r.left + r.right) // 2, (r.top + r.bottom) // 2
                if h.left <= cx <= h.right and row_r.top <= cy <= row_r.bottom and r.width() < (row_r.width() * 0.9):
                    res.append(el)
            return res

        items = []
        for row in grid.descendants():
            try:
                if row.element_info.control_type not in ("DataItem", "ListItem"):
                    continue
                row_r = row.rectangle()
                if row_r.height() <= 0 or row_r.top < done_h.bottom - 2:
                    continue
                parts = row.descendants()
            except Exception:
                continue
            box, state = None, None
            for el in under(parts, done_h, row_r):
                st = toggle_state(el)
                if st is not None:
                    box, state = el, st
                    break
            name = ""
            if name_h is not None:
                name = next((t for t in (cell_text(e) for e in under(parts, name_h, row_r)) if t), "")
            if filt_h is not None and not any(cell_text(e) for e in under(parts, filt_h, row_r)):
                continue  # no previous-visit entry, so not carried forward
            if prev_h is not None and not cell_truthy(under(parts, prev_h, row_r)):
                continue  # not performed last visit
            items.append({"name": name or "(unnamed activity)", "box": box, "state": state,
                          "top": row_r.top})
        items.sort(key=lambda i: i["top"])
        return items

    def scroll_grid(self, grid, clicks):
        r = grid.rectangle()
        self.pg.scroll(clicks, x=(r.left + r.right) // 2, y=(r.top + r.bottom) // 2)
        time.sleep(0.4)

    def skipped_by_recipe(self, step, name):
        return any(re.search(rx, name, re.I) for rx in step.get("skip_activities", []))

    def done_column_uia(self, n, step, timeout):
        grid = self.grid_for(step, timeout)
        pages = step.get("max_pages", 10)
        clicks = step.get("scroll_clicks", 5)

        # pass 1: read every row (scrolling through long lists)
        first = self.uia_page(step, grid)
        if first is None:
            return None
        status, order, unreadable, prev = {}, [], [], None
        page = first
        for _ in range(pages):
            sig = tuple((i["name"], i["state"]) for i in page)
            if sig == prev:
                break
            for i in page:
                if i["state"] is None:
                    if i["name"] not in unreadable:
                        unreadable.append(i["name"])
                    continue
                if i["name"] not in status:
                    order.append(i["name"])
                    status[i["name"]] = i["state"]
                elif i["state"] != 1:
                    status[i["name"]] = i["state"]
            prev = sig
            self.failsafe()
            self.scroll_grid(grid, -clicks)
            page = self.uia_page(step, grid) or []
        if not order and unreadable:
            return None  # boxes not readable as controls; let the image method try

        already = [nm for nm in order if status[nm] == 1]
        todo = [nm for nm in order if status[nm] != 1 and not self.skipped_by_recipe(step, nm)]
        if unreadable:
            say(f"  Could not read the Done box for: {', '.join(unreadable)}. Left unchanged.")
        if not todo:
            return f"nothing to mark ({len(already)} already Done)"
        if self.mode == "dry":
            say("  Would mark Done: " + ", ".join(todo))
            return f"would mark {len(todo)} activit(ies)"
        if step.get("confirm_list", True) or self.mode == "step":
            todo = review_list(todo, f"Mark these {len(todo)} activities as Done today?")
            if not todo:
                return "nothing marked"

        # pass 2: back to the top and click the approved rows
        for _ in range(pages + 1):
            self.scroll_grid(grid, clicks * 3)
        remaining, marked, failed, prev = set(todo), [], [], None
        for _ in range(pages + 1):
            page = self.uia_page(step, grid) or []
            for i in page:
                if i["name"] in remaining and i["box"] is not None:
                    self.failsafe()
                    if i["state"] != 1:
                        self.el_click(i["box"])
                        time.sleep(0.25)
                        if toggle_state(i["box"]) != 1:
                            failed.append(i["name"])
                            remaining.discard(i["name"])
                            continue
                    marked.append(i["name"])
                    remaining.discard(i["name"])
            sig = tuple(i["name"] for i in page)
            if not remaining or sig == prev:
                break
            prev = sig
            self.scroll_grid(grid, -clicks)
        msg = f"marked {len(marked)} Done"
        if marked:
            msg += " (" + ", ".join(marked) + ")"
        if already:
            msg += f", {len(already)} were already Done"
        if failed or remaining:
            raise StepError(msg + f". Did not change: {', '.join(failed + sorted(remaining))}")
        return msg

    def done_column_image(self, n, step, timeout):
        """For screens where the grid can't be read (Citrix, custom-drawn grids)."""
        import numpy as np
        import cv2
        if not step.get("unchecked_image"):
            raise StepError("Couldn't read the Activities grid. Add 'unchecked_image' "
                            "(a small screenshot of an empty Done box) to this step.")
        un = cv2.imread(str(self.base_dir / step["unchecked_image"]))
        if un is None:
            raise StepError(f"Image file not found: {step['unchecked_image']}")
        h, w = un.shape[:2]
        thr = step.get("match_threshold", 0.85)
        wl, wt, ww, wh = self.window_region()
        col = step.get("column")  # [left, right] in pixels from the window's left edge
        region = (wl + col[0], wt, col[1] - col[0], wh) if col else (wl, wt, ww, wh)

        def empty_boxes():
            shot = cv2.cvtColor(np.array(self.shot(region)), cv2.COLOR_RGB2BGR)
            res = cv2.matchTemplate(shot, un, cv2.TM_CCOEFF_NORMED)
            ys, xs = np.where(res >= thr)
            cand = sorted(zip(res[ys, xs], xs, ys), reverse=True)
            kept = []
            for _, x, y in cand:
                if all(abs(x - kx) > w // 2 or abs(y - ky) > h // 2 for kx, ky in kept):
                    kept.append((int(x), int(y)))
            return sorted((region[0] + x + w // 2, region[1] + y + h // 2) for x, y in kept)

        prev_col = step.get("previous_column")
        ck = cv2.imread(str(self.base_dir / step["checked_image"])) if step.get("checked_image") else None
        if step.get("previous_header") and (prev_col is None or ck is None):
            raise StepError("Couldn't read the Activities grid, so Autopilot can't tell which "
                            "activities were done last visit. Add 'previous_column' and "
                            "'checked_image' to this step. Nothing was marked.")

        def was_previous(pt):
            if not prev_col:
                return True
            band = (wl + prev_col[0], pt[1] - h, prev_col[1] - prev_col[0], 2 * h)
            shot = cv2.cvtColor(np.array(self.shot(band)), cv2.COLOR_RGB2BGR)
            if shot.shape[0] < ck.shape[0] or shot.shape[1] < ck.shape[1]:
                return False
            return cv2.matchTemplate(shot, ck, cv2.TM_CCOEFF_NORMED).max() >= thr

        def row_name(pt):
            try:
                band = self.shot((wl, pt[1] - h, max(1, pt[0] - wl - w), 2 * h))
                band = band.resize((band.width * 2, band.height * 2))
                words = read_screen_words(band, self.recipe)["text"]
                return " ".join(t for t in words if t and t.strip()) or "(unread row)"
            except Exception:
                return "(row name unavailable)"

        total, pages = 0, step.get("max_pages", 10)
        for page in range(pages):
            self.failsafe()
            pts = [pt for pt in empty_boxes() if was_previous(pt)]
            if not pts:
                break
            names = [row_name(pt) for pt in pts]
            rows = list(zip(names, pts))
            rows = [r for r in rows if not self.skipped_by_recipe(step, r[0])]
            if self.mode == "dry":
                for nm, pt in rows:
                    self.pg.moveTo(*pt, duration=0.3)
                say("  Would mark Done: " + ", ".join(nm for nm, _ in rows))
                return f"found {len(rows)} empty Done box(es) on screen"
            if step.get("confirm_list", True) or self.mode == "step":
                keep = review_list([nm for nm, _ in rows], f"Page {page + 1}: mark these as Done today?")
            else:
                keep = [nm for nm, _ in rows]
                say("  Marking Done: " + ", ".join(keep))
            for nm, pt in rows:
                if nm in keep:
                    self.failsafe()
                    self.pg.click(*pt)
                    total += 1
            time.sleep(0.4)
            if len(keep) < len(rows):
                break  # skipped rows stay empty; stop rather than re-offer them
            before = [pt for pt in empty_boxes() if was_previous(pt)]
            if before:
                raise StepError(f"{len(before)} Done box(es) still look empty after clicking.")
            self.pg.scroll(-step.get("scroll_clicks", 5), x=pts[0][0], y=pts[0][1])
            time.sleep(0.4)
            if not empty_boxes():
                break
        return f"marked {total} Done"

    # ---- run one step
    def execute(self, n, step):
        act = step["action"]
        timeout = step.get("timeout", self.recipe.get("settings", {}).get("timeout", 8))
        self.failsafe()

        if act == "wait":
            time.sleep(step.get("seconds", 1))
            return "waited"
        if act == "pause":
            input("  " + step.get("message", "Paused. Press Enter to continue."))
            return "resumed"
        if act == "focus_window":
            self.win.set_focus()
            try:
                title = self.win.window_text()
            except Exception:
                title = "?"
            return f"focused the window titled '{title}'"
        if act == "switch_window" and self.recipe["window"].get("process"):
            from pywinauto import Desktop
            backend = self.recipe["window"].get("backend", "uia")
            proc = self.recipe["window"]["process"].lower()
            current = self.win.wrapper_object().handle
            end = time.time() + timeout
            while time.time() < end:
                h = foreground_handle()
                if h and h != current:
                    spec = Desktop(backend=backend).window(handle=h)
                    try:
                        if exe_of(spec.wrapper_object()).lower() == proc:
                            self.win = spec
                            return "switched to the note window"
                    except Exception:
                        pass
                time.sleep(0.5)
            return "note opened in the same window"
        if act == "switch_window":
            from pywinauto import Desktop
            spec = Desktop(backend=self.recipe["window"].get("backend", "uia")).window(
                title_re=step["title_re"], found_index=step.get("found_index", 0))
            try:
                spec.wait("exists visible", timeout=timeout)
            except Exception:
                raise StepError(f"No window matching {step['title_re']!r} appeared.")
            self.win = spec
            self.win.set_focus()
            return "switched window"
        if act == "double_click_patient" and step.get("list") and self.mode != "dry":
            drafts = self.find_drafts(step)
            if drafts:
                (x, y), date = drafts[0]
                if self.mode == "step" and not self.confirm(n, {**step, "name": f"open the draft dated {date}"}):
                    raise StepError("Skipped by user.")
                self.remember_normal_windows()
                self.blocked_seen = False
                self.pg.doubleClick(x, y)
                time.sleep(step.get("open_settle", 2.0))
                cleared, where = self.clear_popups(step)
                if cleared:
                    say(f"    closed {cleared} pop-up(s) with OK ({where})")
                if where == "back on the dashboard" and cleared:
                    say("    Esc went back to the dashboard; opening the note again")
                    drafts = self.find_drafts(step)
                    if drafts:
                        (x, y), date = drafts[0]
                        self.pg.doubleClick(x, y)
                        time.sleep(step.get("open_settle", 2.0))
                        self.clear_popups(step)
                state = self.wait_for_open(step, step.get("open_timeout", 15))
                if state == "open":
                    more = f" ({len(drafts)} drafts; opened the earliest)" if len(drafts) > 1 else ""
                    self.note_date = long_date(date)
                    return f"opened {self.full_name}'s Daily Note dated {date}{more}"
                self.back_to_dashboard(step)
                if state == "blocked":
                    raise StepError(f"the note dated {date} would not open: a prior note must be completed first")
                if getattr(self, "require_daily_heading", False):
                    raise StepError(f"the draft dated {date} was not a Daily Note (the Description column "
                                    "wasn't visible on the dashboard), so it was left alone")
                n_enter = getattr(self, "open_enters", 0)
                raise StepError(f"the note dated {date} did not come up"
                                + (f", even after pressing Enter {n_enter} times" if n_enter else "")
                                + "; it was closed and the next patient started")
            if not step.get("fallback_schedule", True):
                seen = getattr(self, "list_seen", [])
                say("    Names read in Draft Clinical Documents: " + (" | ".join(seen[:40]) or "none"))
                raise StepError(f"No Daily Note draft for {self.patient[0]} {self.patient[1]} in Draft Clinical "
                                f"Documents ({len(seen)} list rows read, scrolled to the bottom). "
                                "Open Show details to see what was read.")
            # no drafts on the dashboard: fall through to the schedule
        if act == "double_click_patient":
            hits, where = [], "on the schedule"
            if step.get("list") and self.mode == "dry":
                hits, info = self.patient_in_list(step)
                if hits:
                    where = info
                elif not step.get("fallback_schedule", True):
                    seen = getattr(self, "list_seen", [])
                    say("    Names read in Draft Clinical Documents: " + (" | ".join(seen[:40]) or "none"))
                    raise StepError(f"No Daily Note draft for {self.patient[0]} {self.patient[1]} in Draft Clinical "
                                    f"Documents ({len(seen)} list rows read). Open Show details to see what was read.")
            if not hits:
                hits = self.find_patient(step)
            if not hits:
                raise StepError("No Daily Note draft for this patient on the dashboard, "
                                "and the name was not found on the schedule.")
            if self.mode == "dry":
                for x, y in hits:
                    self.pg.moveTo(x, y, duration=0.4)
                    time.sleep(0.3)
                return f"found the patient {where} ({len(hits)} match{'es' if len(hits) > 1 else ''})"
            x, y = self.pick_point(step, hits, default="ask_if_many")
            if self.mode == "step" and not self.confirm(n, step):
                return "skipped"
            self.pg.doubleClick(x, y)
            return f"opened the patient's visit (found {where})"
        if act == "verify_patient":
            if self.mode == "dry":
                return "would confirm the patient's name is on screen"
            if step.get("line_text"):
                rx = self.patient_rx()
                lines = [" ".join(w["text"] for w in ws) for ws in screen_lines(self.screen_words())]
                if any(re.search(step["line_text"], t, re.I) and rx.search(t) for t in lines) or \
                        self.note_open_for_patient(lines, rx, step["line_text"]):
                    return "patient confirmed"
                raise StepError("The open note does not show this patient's name. "
                                "Stopping before anything is changed.")
            if not self.find_patient(step):
                raise StepError("The open note does not show this patient's name. "
                                "Stopping before anything is changed.")
            return "patient confirmed"
        if act == "reword":
            el = self.find(step["target"], timeout)
            original = self.read_field(el)
            if not original.strip():
                return "field is empty, nothing to reword"
            cfg = {**self.recipe.get("reword", {}), **step.get("reword", {})}
            new = reword_text(original, self.patient, cfg)
            if self.mode == "dry":
                say("    Would change it to:\n    " + new.replace("\n", "\n    "))
                return "reworded (not written)"
            if self.mode == "step":
                say("    New wording:\n    " + new.replace("\n", "\n    "))
                if not self.confirm(n, step):
                    return "skipped"
            self.act_type(el, new, append=False)
            return "reworded"
        if act == "click_text" and step.get("tab"):
            return self.click_tab(n, step, timeout)
        if act == "click_text":
            def look():
                found = self.wait_for_text(step, step.get("wait_for", timeout))
                if not found and step.get("color_fallback"):
                    found = self.color_button(step["color_fallback"], self.screen_words())
                return found
            hit = look() if step.get("if_present") else self.find_with_scroll(look, step)
            if not hit:
                if step.get("if_present"):
                    return "not on screen, skipped"
                raise StepError(f"Could not find the text {step['text']!r} on screen.")
            dx, dy = step.get("offset_h", [0, 0])
            x, y = hit["cx"] + dx * hit["h"], hit["cy"] + dy * hit["h"]
            navigate = step.get("navigate", False)  # tabs and pop-ups: safe to click in a dry run
            if self.mode == "dry" and not navigate:
                self.pg.moveTo(x, y, duration=0.3)
                return "found it"
            if self.mode == "step" and not self.confirm(n, step):
                return "skipped"
            (self.pg.doubleClick if step.get("double") else self.pg.click)(x, y)
            self.edited = self.edited or not navigate
            time.sleep(step.get("settle", 0.8))
            return "clicked"
        if act == "check_text":
            el = self.uia_checkbox(step.get("uia_name", step["text"])) if step.get("uia", True) else None
            if el is not None and toggle_state(el) is not None:
                if toggle_state(el) == 1:
                    return "already checked (accessibility)"
                if self.mode == "dry":
                    return "found the box (accessibility)"
                if self.mode == "step" and not self.confirm(n, step):
                    return "skipped"
                self.edited = True
                wl, wt, ww, wh = self.window_region()

                def on_screen():
                    try:
                        r = el.rectangle()
                        return r.width() > 0 and wt <= (r.top + r.bottom) / 2 <= wt + wh - 4
                    except Exception:
                        return False
                if not on_screen():  # laptop: scroll the page until the box is in view
                    self.find_with_scroll(lambda: True if on_screen() else None, step)
                ways = [("a real click", lambda: self.el_click(el))] if on_screen() else []
                ways += [("accessibility", lambda: el.toggle()), ("accessibility", lambda: el.iface_toggle.Toggle())]
                for how, do in ways:
                    try:
                        do()
                    except Exception:
                        continue
                    time.sleep(1.0)  # let Raintree register it, then make sure it stuck
                    if toggle_state(el) == 1:
                        time.sleep(1.0)
                        if toggle_state(el) == 1:
                            return f"checked ({how}, confirmed by accessibility)"
                say("    (couldn't tick the box through accessibility; using the screen instead)")
            hit = self.find_with_scroll(lambda: self.wait_for_text(step, timeout), step)
            if not hit:
                raise StepError(f"Could not find the label {step['text']!r} on screen, even after scrolling.")
            h = hit["h"]
            bx, by = hit["left"] + step.get("box_offset_h", -1.3) * h, hit["cy"]
            limit = step.get("dark_threshold", 0.08)
            if self.dark_fraction(bx, by, 1.4 * h) > limit:
                return "already checked"
            if self.mode == "dry":
                self.pg.moveTo(bx, by, duration=0.3)
                return "found the box (not checked yet)"
            if self.mode == "step" and not self.confirm(n, step):
                return "skipped"
            import numpy as np
            half = int(max(4, 0.8 * h))
            area = (int(bx - half), int(by - half), 2 * half, 2 * half)
            look = lambda: np.array(self.shot(area).convert("L")).astype(float)
            for x, y in ((bx, by), (hit["left"] + h, hit["cy"])):
                before = look()
                self.edited = True
                self.pg.click(x, y)
                time.sleep(0.6)
                if self.dark_fraction(bx, by, 1.4 * h) > limit:
                    return "checked"
                if np.abs(look() - before).mean() > 4:
                    return "checked"  # the box changed; clicking again would uncheck it
            raise StepError("Clicked, but the box does not look checked. Check it by hand.")
        if act == "select_text":
            from pywinauto.keyboard import send_keys
            if step.get("uia", True):
                res = self.uia_select_reason(n, step)
                if res:
                    return res
            def find_label():
                words = self.screen_words()
                lab = (self.locate_text({"text": step["label"], "near": step.get("near")}, words) or
                       self.locate_text({"text": r"^$", "fuzzy": step.get("label_fuzzy", "Reason"),
                                         "near": step.get("near")}, words))
                if lab or not step.get("near"):
                    return lab
                # the label itself can't be read: place it from the label beside it on the same row
                # (e.g. 'Foto not required ... Reason: [field]')
                anchors = find_phrases(words, step["near"])
                if not anchors:
                    return None
                a0 = max(anchors, key=lambda b: b["cy"])
                ah = a0["h"]
                aw = a0["right"] - a0["left"]  # the label's width scales exactly with the text size
                right = a0["right"] + step.get("label_right_from_near_w", 2.12) * aw
                say("    (Reason label not readable; placing the list from 'Foto not required' on the same row)")
                return {"left": right - 0.45 * aw, "right": right, "top": a0["top"], "bottom": a0["bottom"],
                        "cx": right - 0.22 * aw, "cy": a0["cy"], "h": ah, "text": "(placed)",
                        "field_x": a0["right"] + step.get("field_center_from_near_w", 3.09) * aw}

            label = self.find_with_scroll(find_label, step)
            if not label:
                raise StepError(f"Could not find {step['label']!r} on screen, even after scrolling.")
            h = label["h"]
            on_field = lambda b: abs(b["cy"] - label["cy"]) < 0.8 * h and b["left"] > label["right"] - h
            # read a roomy area (a tight crop clips the letters), then keep only text on the field's own line
            field_area = (int(label["right"]), int(label["cy"] - 1.6 * h), int(24 * h), int(3.2 * h))

            def list_still_open():
                ws = self.screen_words()
                return any(not on_field(b) for b in find_phrases(ws, step["option"]))

            def field_shows():
                """The field itself (not the list next to it) shows the choice, and the list is closed."""
                ws = self.screen_words(field_area)
                hit = [b for b in (find_phrases(ws, step["option"]) or
                                   (fuzzy_phrases(ws, step["option_fuzzy"]) if step.get("option_fuzzy") else []))
                       if abs(b["cy"] - label["cy"]) < 0.6 * h]
                return bool(hit) and not list_still_open()

            if field_shows():
                return "already selected"
            fx = label.get("field_x") or (label["right"] + step.get("open_offset_h", 6) * h)
            if self.mode == "dry":
                self.pg.moveTo(fx, label["cy"], duration=0.3)
                return "found the list (nothing picked yet)"
            if self.mode == "step" and not self.confirm(n, step):
                return "skipped"
            self.edited = True
            if step.get("rows_down"):
                # the choice is always N rows down the list: open it, Down N times, Enter.
                # If the field can't be read to confirm, do the same thing once more - never other rows.
                rows = int(step["rows_down"])
                for attempt in range(2):
                    if attempt and field_shows():
                        return f"selected ({rows} rows down)"
                    self.pg.click(fx, label["cy"])
                    time.sleep(0.7)
                    send_keys("{DOWN}" * rows)
                    time.sleep(0.4)
                    send_keys("{ENTER}")
                    time.sleep(0.8)
                    if field_shows():
                        return f"selected ({rows} rows down)"
                if step.get("trust_rows_down", True):
                    raise StepError(f"Selected {rows} rows down, but couldn't read the field to confirm it. "
                                    "Glance at the Reason.")
                say(f"    (the field didn't show the choice after {rows} rows down; reading the list instead)")
            # 1) open the list and click the choice (wait up to a few seconds for it to appear)
            self.pg.click(fx, label["cy"])
            end_at = time.time() + step.get("list_wait", 3.0)
            while time.time() < end_at:
                ws = self.screen_words()
                opts = [b for b in (find_phrases(ws, step["option"]) or
                                    (fuzzy_phrases(ws, step["option_fuzzy"]) if step.get("option_fuzzy") else []))
                        if not on_field(b)]
                if opts:
                    pick = nearest(opts, [{"cx": fx, "cy": label["cy"]}])
                    self.pg.click(pick["cx"], pick["cy"])
                    time.sleep(0.8)
                    if field_shows():
                        return "selected"
                    break
                time.sleep(0.4)
            # 2) the list didn't show or the click didn't take. Try each choice in turn:
            #    Home, Down k times, Enter. This works whether the list is open or closed, and
            #    never uses Esc (Esc leaves the note).
            for k in range(step.get("max_choices", 15)):
                self.failsafe()
                send_keys("{HOME}" + "{DOWN}" * k)
                time.sleep(0.3)
                send_keys("{ENTER}")
                time.sleep(0.6)
                if field_shows():
                    return f"selected (choice {k + 1} in the list)"
            raise StepError("Could not pick the reason. Pick 'Patient not appropriate' by hand.")
        if act == "reword_box":
            hook = getattr(self, "on_step", None)
            if hook:
                hook(f"{step.get('name', 'Rewording')}: rewording, this can take a minute")
            head = self.find_with_scroll(
                lambda: self.wait_for_text({"text": step["heading"], "fuzzy": step.get("fuzzy")}, timeout), step)
            if not head:
                raise StepError(f"Could not find the heading {step['heading']!r} on screen.")
            dx, dy = step.get("click_offset_h", [3, 2.7])
            usual_spot = (head["left"] + dx * head["h"], head["cy"] + dy * head["h"])
            rows = pick_box_rows(self.screen_words(), head)
            # 1) click ON the box's own text (so it can't be the pain scale), 2) the usual spot below the heading.
            tries = [("on the box's text", (r["x"], r["y"]), r) for r in rows[:2]] + [("at the usual spot", usual_spot, None)]
            original = None
            for how, (x, y), row in tries:
                self.pg.click(x, y)  # put the cursor in the box (reading only)
                time.sleep(0.3)
                got = self.copy_all_text()
                if got is None:
                    continue
                target = row["tokens"] if row else (rows[0]["tokens"] if rows else None)
                if target is not None:  # we know what the box says: the copy must match it
                    if text_overlap(got, target) >= step.get("match_min", 0.5):
                        original = got
                        break
                    say(f"    (clicked {how}, but what was copied does not match the box; trying another way)")
                elif len(re.findall(r"[A-Za-z]{3,}", got)) >= 3:  # nothing readable to compare with, but real words were copied
                    original = got
                    break
            if original is None:
                raise StepError(f"Could not get into the {step.get('name', 'text')} box: the click landed somewhere else "
                                "(for example the pain rating scale), or the box is empty. Nothing was changed. "
                                "Check this box by hand.")
            cfg = {**self.recipe.get("reword", {}), **step.get("reword", {})}
            if step.get("date_prefix"):
                date = getattr(self, "note_date", None) or self.read_note_date() or time.strftime("%m/%d/%Y")
                body = LEAD_DATE.sub("", original, count=1)
                new = f"{date}: " + reword_text(body, self.patient, cfg).strip()
            else:
                new = reword_text(original, self.patient, cfg)
            self.check_similarity(step, new)
            show = lambda t: "\n      " + t.strip().replace("\n", "\n      ")
            if self.mode in ("dry", "step"):
                say("    NOW:" + show(original))
                say("    NEW:" + show(new))
            if self.mode == "dry":
                return "reworded (not written)"
            if self.mode == "step":
                if not self.confirm(n, step):
                    return "skipped"
            from pywinauto.keyboard import send_keys
            import pyperclip
            pyperclip.copy(new)
            send_keys(self.select_keys or self.SELECT_ALL[0])  # everything highlighted, then replaced
            time.sleep(0.3)
            self.edited = True
            send_keys("^v")
            time.sleep(0.6)
            norm = lambda t: " ".join(t.split())
            check = self.copy_all_text() or ""
            if norm(check) != norm(new):
                if norm(new) in norm(check):
                    raise StepError("Some of the old text is still in the box next to the new wording. "
                                    "Fix this box by hand.")
                raise StepError("Pasted the new wording, but the box does not match it. Check the box by hand.")
            return "reworded"
        if act == "answer_popup":
            end = time.time() + step.get("wait_for", 8)
            anchor = None
            while time.time() < end and not anchor:
                self.failsafe()
                anchor = self.locate_text({"text": step["when_text"]})
                if not anchor:
                    time.sleep(0.5)
            if not anchor:
                return "pop-up did not appear"
            if self.mode == "step" and not self.confirm(n, step):
                return "skipped"
            from pywinauto.keyboard import send_keys
            send_keys(step.get("keys", "%n"))
            time.sleep(1.0)
            if not self.locate_text({"text": step["when_text"]}):
                return "answered"
            dx, dy = step.get("fallback_offset_h", [10.5, 6])
            self.pg.click(anchor["left"] + dx * anchor["h"], anchor["cy"] + dy * anchor["h"])
            time.sleep(1.0)
            if self.locate_text({"text": step["when_text"]}):
                raise StepError("The pop-up is still open. Answer it by hand, then run again.")
            return "answered (by clicking)"
        if act == "done_from_previous":
            return self.done_from_previous(n, step) + self.skip_summary()
        if act == "read_back_charges":
            return self.read_back_charges(step)
        if act == "check_skipped_charges":
            if not self.skip_rx:
                return "no skip list for this patient"
            if self.mode == "dry":
                return "would check Charges for skipped items"
            hits = find_phrases(self.screen_words(), self.skip_rx)
            if hits:
                shown = ", ".join(sorted({h["text"] for h in hits}))[:60]
                raise StepError(f"A skipped item still shows under Charges ({shown}). Autopilot never deletes "
                                "charges, so please remove it by hand.")
            return "no skipped items under Charges"
        if act == "clear_popups":
            if self.mode == "dry":
                return "would press OK on any pop-ups"
            cleared, where = self.clear_popups(step)
            return f"closed {cleared} pop-up(s) with OK; {where}" if cleared else f"no pop-ups ({where})"
        if act == "save_and_exit":
            if self.mode == "dry":
                return "would save and exit"
            return self.save_and_exit(step)
        if act == "save_and_return":
            if self.mode == "dry":
                return "would save, then Save and Return to Note"
            return self.save_and_return(step)
        if act == "go_to_drafts":
            if not self.go_to_drafts(step):
                raise StepError("Could not get to the dashboard's sign-off tab (Draft Clinical Documents). "
                                "Is the Dashboard button showing?")
            return "on the dashboard's sign-off tab"
        if act == "back_to_dashboard":
            if self.mode == "dry":
                return "would go back to the dashboard"
            if not self.back_to_dashboard(step):
                raise StepError("Could not get back to the dashboard.")
            return "back on the dashboard"
        if act == "check_done_column":
            result = self.done_column_uia(n, step, timeout)
            if result is None:
                result = self.done_column_image(n, step, timeout)
            return result
        if act in ("click_color", "double_click_color"):
            hits = self.find_color(step)
            if not hits:
                raise StepError("No active visit found (no squares of that color on screen).")
            if self.mode == "dry":
                for x, y in hits:
                    self.pg.moveTo(x, y, duration=0.4)
                    time.sleep(0.3)
                return f"found {len(hits)} active visit(s)"
            x, y = self.pick_point(step, hits)
            if self.mode == "step" and step.get("pick", "ask") != "ask" and not self.confirm(n, step):
                return "skipped"
            if act == "double_click_color":
                self.pg.doubleClick(x, y)
            else:
                self.pg.click(x, y)
            return f"opened visit at {x},{y}"
        if act == "key":
            if self.mode == "dry":
                return f"would press {step['keys']}"
            if self.mode == "step" and not self.confirm(n, step):
                return "skipped"
            from pywinauto.keyboard import send_keys
            send_keys(step["keys"])
            return "pressed keys"
        if act == "image_click":
            pt = self.act_image(step, timeout)
            if self.mode == "dry":
                self.pg.moveTo(pt.x, pt.y, duration=0.3)
                return f"found image at {pt.x},{pt.y}"
            if self.mode == "step" and not self.confirm(n, step):
                return "skipped"
            self.pg.click(pt.x, pt.y)
            return "clicked image"

        el = self.find(step["target"], timeout)
        try:
            el.draw_outline(colour="green", thickness=3)
        except Exception:
            pass
        if self.mode == "dry":
            return "found"
        if self.mode == "step" and not self.confirm(n, step):
            return "skipped"

        if act == "click":
            self.el_click(el)
            return "clicked"
        if act == "double_click":
            self.el_click(el, double=True)
            return "double-clicked"
        if act == "check":
            return self.act_check(el, True)
        if act == "uncheck":
            return self.act_check(el, False)
        if act == "type":
            text = fill(step.get("value", ""), self.note)
            if not text.strip() and step.get("skip_if_empty", True):
                return "nothing to type, skipped"
            return self.act_type(el, text, step.get("append", False))
        if act == "select":
            return self.act_select(el, fill(step.get("value", ""), self.note))
        raise StepError(f"Unhandled action {act}")

    # ---- run all
    def run_steps(self, steps):
        """Run the steps for the current patient. Returns (ok, message)."""
        self.edited = False
        self.to_check = []
        failed = 0
        for n, step in enumerate(steps, 1):
            if "action" not in step:
                continue
            label = step.get("name", f"{step['action']} {describe(step)}")
            if not should_run(step, self.note):
                say(f"  [{n}] skip  {label} (condition '{step['when']}' not met)")
                continue
            t0 = time.time()
            try:
                self.cur_step = label
                WATCH.beat(label)
                self.detail(f"step {n} start: {label}")
                hook = getattr(self, "on_step", None)
                if hook:
                    hook(label)
                if self.mode != "dry" and step.get("action") not in (
                        "focus_window", "go_to_drafts", "double_click_patient", "clear_popups"):
                    stray = self.close_window_popups()
                    if stray:
                        say(f"    closed {stray} pop-up(s) (OK) before this step")
                if self.mode != "dry" and step.get("action") not in (
                        "focus_window", "go_to_drafts", "double_click_patient", "clear_popups"):
                    self.settle_layout()
                result = self.execute(n, step)
                self.detail(f"step {n} ok ({time.time() - t0:.1f}s): {result}")
                say(f"  [{n}] ok    {label}: {result}")
                self.audit_steps.append([label, "ok"])
                log.info("step %s %s %s -> %s", n, step["action"], describe(step), result)
            except (StepError, Abort, KeyboardInterrupt):
                raise_it = True
                import sys as _sys
                err = _sys.exc_info()[1]
                if isinstance(err, StepError):
                    raise_it = False
                if raise_it:
                    raise
                e = err
                failed += 1
                self.to_check.append(f"{label}: {str(e)[:140]}")
                say(f"  [{n}] FAIL  {label}: {e}")
                self.audit_steps.append([label, "failed"])
                self.detail(f"step {n} FAILED ({time.time() - t0:.1f}s, "
                            f"{'required: patient stops here' if step.get('required', True) else 'optional: carries on'}): {e}")
                self.detail(f"screen at the failure: {self.landmarks()}")
                shot = self.save_failure_shot(label)
                if shot:
                    self.detail(f"screenshot: {shot}")
                if shot:
                    say(f"    screenshot saved: {shot} (it shows patient information and is deleted after a few days)")
                log.warning("step %s %s failed: %s", n, step["action"], e)
                if step.get("required", True) and self.mode != "dry":
                    return False, f"{label}: {e}"
            except Exception as e:  # something unexpected: record it as this step failing, keep the queue going
                failed += 1
                try:
                    import traceback
                    where = " <- ".join(f"{fr.name} line {fr.lineno}" for fr in reversed(traceback.extract_tb(e.__traceback__)[-4:]))
                except Exception:
                    where = ""
                self.detail(f"step {n} UNEXPECTED {type(e).__name__} ({time.time() - t0:.1f}s) in {where}")
                self.detail(f"screen at the failure: {self.landmarks()}")
                e = StepError(f"unexpected problem ({type(e).__name__}: {e})")
                self.to_check.append(f"{label}: {str(e)[:140]}")
                say(f"  [{n}] FAIL  {label}: {e}")
                self.audit_steps.append([label, "failed"])
                shot = self.save_failure_shot(label)
                if shot:
                    say(f"    screenshot saved: {shot} (it shows patient information and is deleted after a few days)")
                log.warning("step %s %s failed: %s", n, step["action"], e)
                if step.get("required", True) and self.mode != "dry":
                    return False, f"{label}: {e}"
        if self.mode == "dry":
            return failed == 0, ("found" if not failed else f"{failed} step(s) failed")
        if failed:
            return True, "check: " + "; ".join(self.to_check)
        return True, "finished"

    def run(self):
        self.connect()
        say(f"Mode: {self.mode}. Press Esc to stop at any time.\n")
        ok, msg = self.run_steps(self.recipe.get("steps", []))
        if not ok:
            raise Abort("Stopped at a required step. Fix the recipe or the screen and run again.")
        say(f"\nDone. {msg}.")
        if self.mode != "dry":
            say("Review the note in Raintree and sign it yourself.")

    def finish_note(self):
        """After a patient: save if anything was changed, then return to the dashboard."""
        notes = []
        if self.edited:
            for st in self.recipe.get("after_each_note", []):
                try:
                    self.cur_step = st.get("name", st["action"])
                    WATCH.beat(self.cur_step)
                    res = self.execute(0, st)
                    say(f"  [after] {st.get('name', st['action'])}: {res}")
                    if self.edited and isinstance(res, str) and res.startswith("not in a note"):
                        notes.append("Autopilot could not see the note on screen to save it, so the changes may not be saved. Check this note.")
                except StepError as e:
                    notes.append(f"{st.get('name', st['action'])} failed: {e}")
        if not self.back_to_dashboard({}):
            raise Abort("Could not get back to the dashboard, so the queue stopped here.")
        return notes + list(getattr(self, "warnings", []))

    # ---- hands-off guard: stand still while the person is using the mouse or keyboard
    def wait_while_paused(self, pf):
        WATCH.pause()  # waiting for a person is not "stuck"
        try:
            say("  PAUSED: the mouse or keyboard was used. Look at Raintree, then press Resume in the Autopilot window (or Stop).")
            if getattr(self, "emit", None):
                self.emit({"t": "paused"})
            while Path(pf).exists():
                if getattr(self, "stop_file", None) and Path(self.stop_file).exists():
                    raise Abort("Stopped from the Autopilot window.")
                if esc_pressed():
                    raise Abort("Stopped with Esc.")
                time.sleep(0.4)
        finally:
            WATCH.resume()
        if getattr(self, "emit", None):
            self.emit({"t": "resumed"})
        say("  Resumed.")
        note = "You used the mouse or keyboard during this note, so Autopilot paused and then resumed. Check this note."
        if note not in self.warnings:
            self.warnings.append(note)
        try:
            self.win.set_focus()
        except Exception:
            pass
        time.sleep(0.6)

    # ---- charges: read the totals back after Transfer From Activities
    def read_back_charges(self, step):
        if self.mode == "dry":
            return "would read back the charge totals"
        cfg = {**DEFAULT_READBACK, **self.recipe.get("settings", {}).get("charges_readback", {}),
               **{k: v for k, v in step.items() if k in DEFAULT_READBACK}}
        if not cfg.get("enabled", True):
            self.charges_verified = True
            return "read-back is switched off in the recipe"
        text = "\n".join(" ".join(w["text"] for w in ws) for ws in screen_lines(self.screen_words()))
        t = re.search(cfg["total_time"], text, re.I | re.S)
        u = re.search(cfg["units"], text, re.I | re.S)
        minutes = int(t.group(1)) if t else None
        units = int(u.group(1)) if u else None
        if minutes is None and units is None:
            raise StepError("Could not read the charge totals (Total Time / Units) on the Charges screen, so they were not "
                            "confirmed. Please check Charges by eye.")
        shown = f"Total Time {minutes if minutes is not None else '?'}, Units {units if units is not None else '?'}"
        if minutes == 0 or units == 0:
            raise StepError(f"Charges show zero ({shown}): nothing seems to have transferred. Please check Charges.")
        if cfg.get("eight_minute_rule") and minutes is not None and units is not None and units != eight_minute_units(minutes):
            raise StepError(f"{units} unit(s) for {minutes} minutes, but the 8-minute rule gives {eight_minute_units(minutes)}. "
                            "Please check Charges.")
        self.charges_verified = True
        self.charges_text = shown
        return shown

    # ---- cloned notes: a reworded note should not match another patient's note from today
    def check_similarity(self, step, text):
        cfg = {**DEFAULT_SIMILARITY, **self.recipe.get("settings", {}).get("similarity", {})}
        if not cfg.get("enabled", True) or self.mode == "dry":
            return
        masked, _ = protect(LEAD_DATE.sub("", text, count=1), self.patient)
        words = norm_words(masked)
        if len(words) < cfg["min_words"]:
            return
        if getattr(self, "sim_store", None) is None:
            self.sim_store = SimilarityStore(Path(self.recipe.get("_dir") or Path(__file__).resolve().parent) / "similarity_cache.json")
        who = getattr(self, "full_name", None) or " ".join(self.patient)
        section = step.get("heading") or step.get("name", "note")
        best = self.sim_store.check_and_add(section, who, words, cfg["max"])
        if best >= cfg["max"]:
            self.warnings.append(f"The reworded {section} is {int(best * 100)}% the same as another patient's note today. "
                                 "Check that it is not a copy.")

    # ---- failure screenshots (they show patient information, so they stay in a local folder and expire)
    def save_failure_shot(self, label):
        cfg = {**DEFAULT_SHOTS, **self.recipe.get("settings", {}).get("failure_screenshots", {})}
        if not cfg.get("enabled", True) or self.mode == "dry":
            return None
        try:
            folder = Path(self.recipe.get("_dir") or Path(__file__).resolve().parent) / cfg["folder"]
            folder.mkdir(exist_ok=True)
            prune_failure_shots(folder, cfg["keep_days"])
            name = f"fail_{time.strftime('%Y%m%d_%H%M%S')}_{len(list(folder.glob('fail_*.png'))) + 1:02d}.png"
            self.shot(self.window_region()).save(folder / name)
            return f"{cfg['folder']}/{name}"
        except Exception:
            return None

    # ---- the Draft Clinical Documents list, for "Queue all drafts"
    def list_drafts(self, days=0, letters=1):
        """Daily Note drafts on the dashboard, grouped by patient: {'ok', 'drafts': [{entry, full, count, dates}], 'other_days'}."""
        self.connect()
        self.go_to_drafts({})
        time.sleep(1.0)
        found, quiet = {}, 0
        scroll_at = None
        for page in range(40):
            self.failsafe()
            words = self.screen_words()
            signed = find_phrases(words, r"Signed\s+Off")
            head = find_phrases(words, r"Draft\s+Clinical\s+Documents")
            x_limit = signed[0]["left"] - 6 if signed else None
            body = [w for w in words if not head or w["top"] > head[0]["bottom"]]
            new = 0
            for r in drafts_from_words(body, x_limit):
                k = (r["first"], r["last"], r["date"])
                if k not in found:
                    found[k] = r
                    new += 1
            if head and scroll_at is None:
                scroll_at = (head[0]["cx"], head[0]["cy"] + 160)
                for _ in range(3):  # back to the top of the list first
                    self.wheel(*scroll_at, 20)
                    time.sleep(0.4)
                continue
            quiet = 0 if new else quiet + 1
            if quiet >= 2 or not scroll_at:
                break
            self.wheel(*scroll_at, -3)
            time.sleep(0.8)
        allrows = list(found.values())
        picked = pick_by_days(allrows, days, getattr(self, "today", None))
        return {"ok": True, "drafts": queue_entries(allrows, picked, letters), "other_days": len(allrows) - len(picked),
                "rows_read": len(allrows)}

    def skip_pattern(self, ids):
        """The skip options chosen for a patient -> (compiled pattern or None, [unknown ids]).
        Options live in the recipe: settings > skip_options, each with an id, a label and a match pattern."""
        opts = {o["id"].upper(): o for o in self.recipe.get("settings", {}).get("skip_options", DEFAULT_SKIP_OPTIONS)}
        parts, unknown = [], []
        for i in ids:
            o = opts.get(i.upper())
            if o:
                parts.append(f"(?:{o['match']})")
            else:
                unknown.append(i)
        return (re.compile("|".join(parts), re.I) if parts else None), unknown

    def skip_summary(self):
        """What the skip list did, for the end of the Activities step (and a warning if it did nothing)."""
        if not getattr(self, "skip_rx", None):
            return ""
        if self.skip_seen:
            return f"; left {len(self.skip_seen)} skipped ({', '.join(sorted(self.skip_seen))})"
        self.warnings.append("Skip list: no activity matching " + "+".join(self.skip_ids)
                             + " with Prev = Yes was found, so nothing was skipped. Check the Activities list.")
        return "; skip list matched nothing"

    def run_queue(self, patients, on_status=None, workflows=None, skips=None):
        raw_tell = on_status or (lambda *a: None)

        def tell(i, status, msg=""):
            if status != "running" and self.mode != "dry":
                try:
                    pt_i = patients[i]
                    write_audit(self.base_dir, {"time": time.strftime("%Y-%m-%dT%H:%M:%S"), "update": APP_VERSION,
                                                "patient": audit_ref(self.base_dir, getattr(self, "full_name", None) or " ".join(pt_i)),
                                                "workflow": (workflows[i] if workflows else 1), "note_date": getattr(self, "note_date", None),
                                                "result": status, "steps": list(getattr(self, "audit_steps", [])),
                                                "skipped_rows": len(getattr(self, "skip_seen", ()) or ()),
                                                "charges": getattr(self, "charges_text", None),
                                                "reasons": reason_codes(msg)},
                                self.recipe.get("settings", {}).get("audit", {}).get("keep_days", 90))
                except Exception:
                    pass   # the audit log must never stop a run
            raw_tell(i, status, msg)
        self.warnings = []
        if self.mode != "dry" and any(st.get("action") == "reword_box" for st in self.recipe.get("steps", [])):
            prewarm_model(self.recipe.get("reword", {}))
        self.connect()
        steps = self.recipe.get("steps", [])
        if self.mode == "dry":  # a dry run can only check that each patient can be found
            steps = [st for st in steps if st.get("action") in ("focus_window", "go_to_drafts", "double_click_patient")]
        say(f"Mode: {self.mode}. {len(patients)} patient(s) in the queue. Press Esc to stop at any time.")
        if self.mode != "dry":
            for w in screen_report(self.recipe)["warnings"]:
                say("  Note: " + w)
            shots = {**DEFAULT_SHOTS, **self.recipe.get("settings", {}).get("failure_screenshots", {})}
            prune_failure_shots(Path(self.recipe.get("_dir") or Path(__file__).resolve().parent) / shots["folder"], shots["keep_days"])
        results = []
        try:
            for k, pt in enumerate(patients, 1):
                self.patient = pt
                private_name(pt[0])
                if workflows:  # 1 = note, 2 = note + charges (per patient)
                    self.note["post_charges"] = (workflows[k - 1] == 2) or bool(getattr(self, "charges_for_all", False))
                self.full_name = None
                self.rt_baseline = None
                self.require_daily_heading = False
                self.note_date = None
                self.save_retried = False
                self.blocked_seen = False
                self.warnings = []
                self.skip_ids = list(skips[k - 1]) if skips else []
                self.skip_rx, unknown_skips = self.skip_pattern(self.skip_ids)
                self.skip_seen = set()
                self.charges_verified = False
                self.audit_steps = []
                self.charges_text = None
                if unknown_skips:  # never guess: an unknown skip name could mean billing something that was meant to be left out
                    say(f"\n=== {k} of {len(patients)}: {pt[0]} {pt[1]} ===")
                    why = ("Skip option " + ", ".join(unknown_skips) + " is not defined in the recipe (settings > skip_options), "
                           "so this patient was not run.")
                    say("  " + why)
                    tell(k - 1, "skipped", why)
                    results.append((pt, False, why))
                    continue
                WATCH.reset()
                self.cur_step = "starting"
                mark = log_mark()
                tell(k - 1, "running", "")  # first, so the window's record of this patient includes its header
                say(f"\n=== {k} of {len(patients)}: {pt[0]} {pt[1]} ===")
                self.detail(f"start: workflow {workflows[k - 1] if workflows else 1}"
                            + (f", skip {', '.join(self.skip_ids)}" if self.skip_ids else "") + f", mode {self.mode}")
                ok, msg = self.run_steps(steps)
                if (self.mode != "dry" and ok and self.note.get("post_charges") and not self.charges_verified
                        and not any("ead back" in c for c in getattr(self, "to_check", []))):  # charges are never plain "Done" without the read-back
                    self.warnings.append("The charge totals were not confirmed, so please check Charges.")
                if self.mode != "dry":
                    notes = self.finish_note()
                    if notes:
                        if ok:  # the note was done and saved; the warnings just need a look
                            base = msg[6:].strip() if msg.startswith("check:") else ("" if msg == "finished" else msg)
                            msg = "check: " + "; ".join(([base] if base else []) + notes)
                        else:
                            msg = msg + "; " + "; ".join(notes)
                results.append((pt, ok, msg))
                if not (ok and msg in ("finished", "found")):
                    for w in self.warnings:
                        self.detail(f"to check: {w}")
                if self.mode == "dry":
                    tell(k - 1, "found" if ok else "notfound", msg)
                elif ok and msg.startswith("check:"):
                    tell(k - 1, "check", msg)
                else:
                    tell(k - 1, "done" if ok else "skipped", msg)
                if ok and msg in ("finished", "found") and log_forget_since(mark):
                    log.info("patient %d of %d: finished properly (its lines were cleared)", k, len(patients))
        except Abort as e:
            say(f"\n{e}")
            if len(results) < len(patients):
                tell(len(results), "notrun", str(e))
        for k in range(len(results) + 1, len(patients)):
            tell(k, "notrun", "")
        say("\n=== Summary ===")
        for pt, ok, msg in results:
            say(f"  {'DONE   ' if ok else 'SKIPPED'} {pt[0]} {pt[1]}: {msg}")
        for pt in patients[len(results):]:
            say(f"  NOT RUN {pt[0]} {pt[1]}")
        if self.mode != "dry":
            say("\nReview each finished note in Raintree and sign it yourself.")
        return results


# ---------------------------------------------------------------- inspect

def inspect(recipe, dump, color=False):
    from pywinauto import Application, Desktop
    import pyautogui
    if color:
        say("Hover over the yellow square. Its color appears here. Ctrl+C to stop.\n")
        last = None
        try:
            while True:
                x, y = pyautogui.position()
                try:
                    rgb = list(pyautogui.pixel(x, y))[:3]
                except Exception as e:
                    rgb = str(e)
                if rgb != last:
                    say(f'"color": {rgb}')
                    last = rgb
                time.sleep(0.3)
        except KeyboardInterrupt:
            say("\nStopped.")
        return
    w = recipe["window"]
    backend = w.get("backend", "uia")
    if dump:
        eng = Engine(recipe, {"sections": {}, "interventions": []}, "dry")
        eng.connect()
        eng.win.print_control_identifiers(filename="controls.txt")
        say("Wrote controls.txt. It can contain on-screen patient data, so delete it when done.")
        return
    say("Hover over a control in Raintree. Its target appears here. Ctrl+C to stop.\n")
    last = None
    try:
        while True:
            x, y = pyautogui.position()
            try:
                info = Desktop(backend=backend).from_point(x, y).element_info
                tgt = {k: v for k, v in {
                    "title": info.name,
                    "auto_id": info.automation_id if backend == "uia" else None,
                    "control_type": info.control_type if backend == "uia" else None,
                    "class_name": info.class_name,
                }.items() if v}
            except Exception as e:
                tgt = {"error": str(e)}
            if tgt != last:
                say(json.dumps(tgt))
                if "Citrix" in str(tgt.get("class_name", "")) or "Transparent" in str(tgt.get("class_name", "")):
                    say("  This looks like a remote (Citrix/RDP) window. Use image_click steps instead.")
                last = tgt
            time.sleep(0.5)
    except KeyboardInterrupt:
        say("\nStopped.")


# ---------------------------------------------------------------- self-check: look, never touch

def self_check(recipe, delay=0):
    """Reports what Autopilot can see and whether the labels it relies on are on screen. It only reads: it sends no
    clicks and no keys, and it prints no patient names or note text (only counts, label wording and button wording)."""
    out = []

    def add(state, text):
        out.append(f"{state:<5} {text}")

    add("INFO", f"Python {sys.version.split()[0]} on {sys.platform}")
    try:
        import pywinauto  # noqa: F401
        add("PASS", "pywinauto (the Windows controls add-on) is installed")
    except Exception as e:
        add("FAIL", f"pywinauto is missing ({e}). Run 'Update add-ons' in the Autopilot folder.")
    rep = screen_report(recipe)
    add("INFO" if rep["scale"] in (None, 100) else "WARN",
        f"Screen {rep['width']}x{rep['height']}, scaling {rep['scale']}%, {rep['monitors']} monitor(s)")
    for w in rep["warnings"]:
        add("WARN", w)
    exe = (recipe.get("window") or {}).get("process", "")
    add("INFO" if exe else "WARN", f"Raintree program: {exe or 'not learned yet (it is learned the first time you run Autopilot)'}")
    if delay:
        time.sleep(delay)
    try:
        eng = Engine(recipe, {"sections": {}, "interventions": [], "post_charges": False}, "dry", None)
    except Exception as e:
        add("FAIL", f"Could not start the screen tools: {e}")
        return out
    region, how = None, "the whole screen"
    try:
        eng.connect(touch=False)  # find Raintree without focusing, moving or maximizing it
        region, how = eng.window_region(), "the Raintree window"
    except Exception as e:
        add("WARN", f"Raintree window not found ({str(e)[:90]}), so the whole screen is read instead")
    try:
        if region is None:
            img = grab()
            region = (0, 0, img.width, img.height)
        words = eng.screen_words(region)
    except Exception as e:
        add("FAIL", f"The text reader could not read the screen: {str(e)[:160]}")
        return out
    add("PASS" if len(words) >= 5 else "FAIL", f"The text reader found {len(words)} words on {how}"
        + ("" if len(words) >= 5 else " (almost nothing: is Raintree showing, and is the screen not locked?)"))
    try:
        if windows_ocr_words(grab((0, 0, 400, 120))) is not None:
            add("PASS", "Reader used: Windows text reader")
        else:
            add("INFO", "Reader used: Tesseract (the Windows text reader was not available)")
    except Exception:
        add("INFO", "Reader used: Tesseract (the Windows text reader was not available)")

    tabs = [t for t in ("Histories", "Subjective", "Activities", "Assessment", "Charges") if find_phrases(words, rf"\b{t}\b")]
    if find_phrases(words, Engine.SAVE_PAGE_RX):
        screen = "the save page"
    elif len(tabs) >= 3:
        screen = "an open note"
    elif find_phrases(words, r"Draft\s+Clinical\s+Documents|Dashboard\s+for"):
        screen = "the dashboard"
    else:
        screen = "an unrecognised screen"
    add("INFO", f"Raintree is showing: {screen}")

    def expect(label, rx):
        add("PASS" if find_phrases(words, rx) else "FAIL", f"label on screen: {label}")

    if screen == "the dashboard":
        expect("Draft Clinical Documents", r"Draft\s+Clinical\s+Documents")
        expect("Signed Off", r"Signed\s+Off")
        expect("the (nn) Sign... tab", r"\(\s*\d+\s*\)\s*Sign")
    elif screen == "an open note":
        for t in ("Histories", "Subjective", "Activities", "Assessment", "Charges"):
            add("PASS" if t in tabs else "WARN", f"tab on screen: {t}")
        for label, rx in (("Foto not required", r"Foto\s+not\s+required"), ("Reason:", r"\bReason\b"),
                          ("Prev / Done columns", r"\bPrev\b"), ("Transfer From Activities", r"Transfer\s+From"),
                          ("Total Time", r"Total\s+Time")):
            if find_phrases(words, rx):
                add("PASS", f"label on screen: {label}")
        text = "\n".join(" ".join(w["text"] for w in ws) for ws in screen_lines(words))
        if find_phrases(words, r"Total\s+Time"):
            cfg = {**DEFAULT_READBACK, **recipe.get("settings", {}).get("charges_readback", {})}
            for key, label in (("total_time", "Total Time"), ("units", "Units")):
                m = re.search(cfg[key], text, re.I | re.S)
                add("PASS" if m else "WARN", f"charge read-back finds {label}: {m.group(1) if m else 'no number found next to it'}")
    elif screen == "the save page":
        expect("Save and Return to Note", Engine.RETURN_RX)
        expect("Save and Exit", r"Save\s*(and|&)\s*Exit")
        add("PASS" if find_phrases(words, Engine.PLAIN_SAVE_RX) else "FAIL", "label on screen: Save")

    kinds = {"Last, First": 0, "First Last": 0}
    for k, ws in enumerate(rows_by_y(words) if screen in ("the dashboard", "an unrecognised screen") else []):
        text = " ".join(w["text"] for w in ws)
        if not (parse_date(text) or re.search(r"\b\d{1,2}:\d{2}\b", text)):
            continue  # a patient line has a date or a time on it; headings and labels don't
        one = [dict(w, line=("row", k)) for w in ws]
        if name_from_words(one, one[0]["cx"], one[0]["cy"], 1):
            kinds["Last, First" if re.search(r"[A-Z][a-z]+\s*,\s*[A-Z][a-z]+", text) else "First Last"] += 1
    if sum(kinds.values()):
        add("INFO", "Patient names read on this screen: " + ", ".join(f"{n} line(s) as '{k}'" for k, n in kinds.items() if n)
            + " (names are not shown or saved)")
    elif screen in ("the dashboard", "an unrecognised screen"):
        add("INFO", "No patient names were read on this screen (open the schedule or sign-off list to check name reading)")

    try:
        main, pid = eng.rt_main()
        pops = [(h, c) for h, c, _ in process_windows(pid) if c not in NOT_POPUPS and h != main] if pid else []
        for h, c in pops:
            labels = [t for t, _ in eng.popup_buttons(h)]
            add("INFO", f"pop-up window ({c}) with buttons: {labels or 'none readable'}"
                        + ("  -> Autopilot would press: " + labels[pick_popup_button(labels)] if pick_popup_button(labels) is not None
                           else "  -> no OK button: Autopilot would press Enter"))
    except Exception:
        pass
    add("INFO", "Nothing was clicked, typed or changed, and nothing was saved.")
    return out


# ---------------------------------------------------------------- diagnose: a report for when something is orange

def diagnose(recipe_path=None):
    """A full plain-text report of what is installed and what works. It contains no patient data and no screen text
    (only counts, versions and settings), so it is safe to send."""
    import platform
    out = []

    def add(state, text=""):
        out.append(f"{state:<5} {text}".rstrip())

    here = Path(__file__).resolve().parent
    out.append(f"Raintree Autopilot diagnostic report  (update {APP_VERSION})  " + time.strftime("%Y-%m-%d %H:%M:%S"))
    out.append("=" * 72)
    add("INFO", f"Folder: {here}")
    loc = read_local(here)
    add("INFO", f"Your own settings ({LOCAL_SETTINGS}): " + (", ".join(sorted(k for k in loc if not k.startswith("_"))) or "none yet")
        + " (updates never replace this file)")
    if re.search(r"\\temp\\|/tmp/|\.zip", str(here), re.I):
        add("WARN", "This folder looks temporary (are you running Autopilot from inside the ZIP file?). Extract the ZIP "
                    "to a normal folder first, then run setup.bat there once.")
    add("INFO", f"Windows: {platform.platform()}")
    add("INFO", f"Python: {sys.executable}")
    add("INFO", f"Python version: {sys.version.split()[0]} ({'64' if sys.maxsize > 2**32 else '32'}-bit)")
    pp = here / "python_path.txt"
    recorded = pp.read_text(encoding="utf-8", errors="replace").strip() if pp.exists() else ""
    add("INFO", f"python_path.txt: {recorded or 'MISSING (setup.bat has not been run in this folder)'}")
    norm = lambda q: str(q).lower().replace("pythonw.exe", "python.exe")
    if recorded and norm(recorded) != norm(sys.executable):
        add("WARN", "This is not the Python that setup.bat recorded, so the add-ons it installed may not be visible here.")

    out.append("")
    out.append("Add-ons (installed by setup.bat)")
    import importlib
    from importlib import metadata
    mods = [("pywinauto", "pywinauto"), ("pyautogui", "pyautogui"), ("cv2", "opencv-python"), ("pyperclip", "pyperclip"),
            ("PIL", "pillow"), ("pytesseract", "pytesseract"), ("numpy", "numpy"),
            ("winrt.runtime", "winrt-runtime"), ("winrt.windows.media.ocr", "winrt-Windows.Media.Ocr"),
            ("winrt.windows.graphics.imaging", "winrt-Windows.Graphics.Imaging"),
            ("winrt.windows.storage.streams", "winrt-Windows.Storage.Streams"),
            ("winrt.windows.globalization", "winrt-Windows.Globalization"),
            ("winrt.windows.foundation", "winrt-Windows.Foundation"),
            ("winrt.windows.foundation.collections", "winrt-Windows.Foundation.Collections"),
            ("winrt.windows.storage", "winrt-Windows.Storage")]
    missing = []
    for mod, dist in mods:
        try:
            importlib.import_module(mod)
            try:
                ver = metadata.version(dist)
            except Exception:
                ver = "?"
            add("PASS", f"{mod} {ver}")
        except Exception as e:
            missing.append(dist)
            add("FAIL", f"{mod}: {type(e).__name__}: {e}")
    if missing:
        add("INFO", "Missing: " + ", ".join(missing) + ". Run setup.bat in this folder (it installs them into this Python).")

    out.append("")
    out.append("Text reading")
    engine = None
    try:
        import asyncio  # noqa: F401
        from winrt.windows.media.ocr import OcrEngine
        engine = OcrEngine.try_create_from_user_profile_languages()
        if engine is None:
            add("FAIL", "Windows has no OCR language for your profile. Add one: Settings > Time & language > Language & region > "
                        "(your language) > Language options > make sure 'Optical character recognition' is installed.")
        else:
            try:
                add("PASS", f"Windows text reader language: {engine.recognizer_language.display_name}")
            except Exception:
                add("PASS", "Windows text reader engine created")
    except Exception as e:
        add("FAIL", f"Windows text reader cannot start: {type(e).__name__}: {e}")
    try:
        img = grab()
        add("INFO", f"Screenshot size: {img.width}x{img.height}")
        img2 = img.resize((img.width * 2, img.height * 2)) if img.width < 2000 else img
        if engine is not None:
            try:
                data = windows_ocr_words(img2)
                n = sum(1 for t in (data or {"text": []})["text"] if t.strip())
                add("PASS" if n else "WARN", f"Windows text reader read {n} words ({_OCR_METHOD.get('ok')} method)")
            except Exception as e:
                add("FAIL", f"Windows text reader error: {e}")
    except Exception as e:
        add("FAIL", f"Could not take a screenshot: {type(e).__name__}: {e}")
        img = None
    recipe = {}
    try:
        recipe = read_recipe(recipe_path) if recipe_path else {}
    except Exception as e:
        add("WARN", f"Could not read the recipe: {e}")
    cmd = recipe.get("settings", {}).get("tesseract_cmd", "")
    import shutil
    on_path = shutil.which("tesseract")
    add("INFO", f"Tesseract (backup text reader): recipe path {cmd or 'none'} ({'exists' if cmd and Path(cmd).exists() else 'not found'}); "
                f"on PATH: {on_path or 'no'}")
    try:
        import pytesseract
        if cmd and Path(cmd).exists():
            pytesseract.pytesseract.tesseract_cmd = cmd
        add("PASS", f"Tesseract works (version {pytesseract.get_tesseract_version()})")
        if img is not None:
            words = pytesseract.image_to_data(img, output_type=pytesseract.Output.DICT)["text"]
            n = sum(1 for t in words if t.strip())
            add("PASS" if n else "WARN", f"Tesseract read {n} words from the screen" + ("" if n else " (is the screen blank or locked?)"))
    except Exception as e:
        add("WARN" if engine is not None else "FAIL", f"Tesseract does not work: {type(e).__name__}: {str(e)[:160]}")

    out.append("")
    out.append("Raintree")
    win = recipe.get("window", {})
    add("INFO", f"Learned Raintree program: {win.get('process') or 'none yet (it is learned the first time you run Autopilot)'}")
    add("INFO", f"Window title pattern: {win.get('title_re', 'raintree')}")
    if win.get("process"):
        found = windows_of_exe(win["process"])
        add("PASS" if found else "WARN", f"Raintree windows found by program: {len(found)}"
            + (f" (maximized: {any(z for _, z, i in found if not i)})" if found else " (open Raintree)"))
    rep = screen_report(recipe)
    if rep["width"]:
        add("INFO", f"Display: {rep['width']}x{rep['height']}, scaling {rep['scale']}%, {rep['monitors']} monitor(s); "
                    f"Raintree's screen: {str(rep.get('raintree_scale')) + '%' if rep.get('raintree_scale') else 'not measured'}; "
                    f"Scaling choice: {rep.get('chosen_scale', 'auto') if rep.get('chosen_scale', 'auto') == 'auto' else rep['chosen_scale'] + '%'}")
    for w in rep["warnings"]:
        add("WARN", w)

    out.append("")
    out.append("Rewording (Ollama)")
    rw = recipe.get("reword", {})
    add("INFO", f"Backend: {rw.get('backend', 'ollama')}, model: {rw.get('ollama_model', 'llama3.1:8b')}, "
                f"address: {rw.get('ollama_url', 'http://localhost:11434')}")
    try:
        import health
        ok, why = health.check_reword(rw)
        add("PASS" if ok else "FAIL", why)
        if not ok and sys.platform == "win32":
            ollama = Path(os.environ.get("LOCALAPPDATA", "")) / "Programs" / "Ollama" / "ollama.exe"
            add("INFO", f"Ollama program: {'found at ' + str(ollama) if ollama.exists() else 'not found at the usual place (' + str(ollama) + ')'}")
    except Exception as e:
        add("WARN", f"Could not run the rewording check: {e}")
    out.append("")
    out.append("End of report. Nothing was clicked, typed or changed, and no patient data is in this report.")
    return out


# ---------------------------------------------------------------- stuck watchdog

def start_watchdog(engine, recipe, emit=None):
    """Start the 'no progress for 1 minute' watchdog. recipe settings: stuck_minutes (0 turns it off),
    stuck_grace_minutes. When it fires it reports the patient and the error (shown in the Errors tab of
    the Autopilot window), and the current patient is skipped so the queue moves on."""
    cfg = recipe.get("settings", {})
    mins = cfg.get("stuck_minutes", 1)
    if not mins:
        return
    WATCH.configure(mins, cfg.get("stuck_grace_minutes", 2))
    plain_input = __import__("builtins").input

    def paused_input(*args, **kw):
        WATCH.pause()
        try:
            return plain_input(*args, **kw)
        finally:
            WATCH.resume()
    if emit is None:
        __import__("builtins").input = paused_input

    def context():
        """Runs on the watchdog's own thread, so it only uses what Autopilot already knows plus plain Windows
        calls that never wait on Raintree. (Update 49 asked Raintree through accessibility here; when Raintree
        was busy that call froze too, so the watchdog never reported anything.)"""
        pt = getattr(engine, "full_name", None) or (" ".join(engine.patient) if getattr(engine, "patient", None) else "")
        step = getattr(engine, "cur_step", "") or ""
        hint = ""
        try:
            main, pid = getattr(engine, "_rt_cache", (None, None))
            base = getattr(engine, "rt_baseline", None)
            if pid and base is not None:
                new = [h for h, cls, (l, t, r, b) in process_windows(pid)
                       if h != main and h not in base and cls not in NOT_POPUPS and (r - l) >= 40 and (b - t) >= 20]
                if new:
                    hint = " A Raintree pop-up was still open."
        except Exception:
            pass
        WATCH.hint = hint
        return pt, step

    def where_stuck():
        """The last few lines of Autopilot's own code it was in (file, line, function: never screen text)."""
        try:
            import traceback
            frame = sys._current_frames().get(threading.main_thread().ident)
            if frame is None:
                return ""
            return "".join(traceback.format_stack(frame)[-8:])
        except Exception:
            return ""

    try:  # the freeze recorder: works even if Python is frozen so hard that no thread can run
        import faulthandler
        hp = Path(recipe.get("_dir") or Path(__file__).resolve().parent) / "hang_report.txt"
        try:
            if hp.exists() and hp.stat().st_size > 2_000_000:
                hp.replace(hp.with_suffix(".old.txt"))
        except OSError:
            pass
        hf = open(hp, "a", encoding="utf-8")
        hf.write(f"\n=== {time.strftime('%Y-%m-%d %H:%M:%S')} Autopilot worker started (update {APP_VERSION}) ===\n")
        hf.flush()
        faulthandler.enable(file=hf)  # also records a hard crash
        WATCH.hang_file = hf
        WATCH.hang_after = max(60, int(cfg.get("hang_report_seconds", 90)))
        WATCH.arm_hang()
    except Exception:
        pass

    def announce(info):
        info = dict(info, error=info["error"] + getattr(WATCH, "hint", ""), time=time.strftime("%H:%M"))
        line = f"STUCK ({info['patient'] or 'no patient yet'}): {info['error']}"
        log.error("stuck: step=%s minutes=%s hard=%s\n%s", info.get("step"), info.get("minutes"), info.get("hard"),
                  where_stuck())
        if emit:
            emit({"t": "log", "m": line})
            emit(dict(info, t="stuck"))
        else:
            print(line, flush=True)

    def on_hard(info):
        announce(info)
        time.sleep(1.0)
        os._exit(3)  # frozen so hard it never checked: end the run so the window can show what happened

    WATCH.start(context, announce, on_hard)


# ---------------------------------------------------------------- main

def ui_pipe():
    """Talk to the Autopilot window over stdin/stdout, one JSON object per line. Returns emit(obj)."""
    import builtins
    emit_lock = threading.Lock()

    def emit(obj):
        with emit_lock:
            sys.stdout.write(json.dumps(obj) + "\n")
            sys.stdout.flush()

    def _say(m=""):
        WATCH.beat(m)
        emit({"t": "log", "m": str(m)})
    globals()["say"] = _say

    def ui_input(prompt=""):
        emit({"t": "ask", "prompt": str(prompt)})
        line = sys.stdin.readline()
        if not line:
            raise Abort("The Autopilot window was closed.")
        return json.loads(line).get("answer", "")

    def ui_input_paused(prompt=""):
        WATCH.pause()  # waiting for a person is not "stuck"
        try:
            return ui_input(prompt)
        finally:
            WATCH.resume()
    builtins.input = ui_input_paused
    return emit


def main():
    p = argparse.ArgumentParser(description="Fill a Raintree visit note automatically.")
    sub = p.add_subparsers(dest="cmd", required=True)

    pi = sub.add_parser("inspect", help="Identify controls in the EMR window")
    pi.add_argument("--recipe", required=True)
    pi.add_argument("--dump", action="store_true", help="Write all controls to controls.txt")
    pi.add_argument("--color", action="store_true", help="Show the screen color under the mouse")

    pr = sub.add_parser("run", help="Run a recipe against the EMR")
    pr.add_argument("--recipe", required=True)
    pr.add_argument("--note", help="note.json or 'clipboard'. Not needed for checkbox-only recipes.")
    pr.add_argument("--patient", help='First name and last initial, e.g. "John D". Not saved or logged.')
    pr.add_argument("--mode", choices=["dry", "step", "run"], default="step",
                    help="dry: find controls only. step: confirm each action. run: no prompts.")

    pot = sub.add_parser("ocr-test", help="Check that the text reader works")
    pot.add_argument("--recipe", help=argparse.SUPPRESS)
    pdg = sub.add_parser("diagnose", help="Write a full report of what is installed and what works (no patient data)")
    pdg.add_argument("--recipe", default=None)
    sub.add_parser("screen-check", help=argparse.SUPPRESS).add_argument("--recipe", required=True)
    psc = sub.add_parser("self-check", help="Look at the screen and report what Autopilot can see (changes nothing)")
    psc.add_argument("--recipe", required=True)
    psc.add_argument("--delay", type=int, default=0, help="seconds to wait first, so you can switch to Raintree")
    pld = sub.add_parser("list-drafts", help=argparse.SUPPRESS)  # used by the window's "Queue all drafts"
    pld.add_argument("--recipe", required=True)
    pld.add_argument("--days", default="0", help="0 = today only, N = the last N days, all = every date")
    pld.add_argument("--letters", type=int, default=1)
    pcs = sub.add_parser("cue-server", help=argparse.SUPPRESS)  # stays running; the Autopilot window's middle-click uses it
    pcs.add_argument("--recipe", required=True)
    pcs.add_argument("--ignore-pid", type=int, default=None)
    prn = sub.add_parser("read-name", help=argparse.SUPPRESS)  # one-shot version
    prn.add_argument("--recipe", required=True)
    prn.add_argument("--x", type=int, required=True)
    prn.add_argument("--y", type=int, required=True)
    pb = sub.add_parser("batch", help="Run the recipe for several patients, one after another")
    pb.add_argument("--recipe", required=True)
    pb.add_argument("--patients", help='e.g. "Donna R, Deborah R, Angelina P"')
    pb.add_argument("--queue", help="text file with one patient per line (default queue.txt)")
    pb.add_argument("--mode", choices=["dry", "step", "run"], default="run")
    pb.add_argument("--post-charges", action="store_true",
                    help="Also go to Charges and click Transfer From Activities before saving")
    pb.add_argument("--ui-pipe", action="store_true", help=argparse.SUPPRESS)
    pb.add_argument("--stop-file", help=argparse.SUPPRESS)
    pb.add_argument("--pause-file", help=argparse.SUPPRESS)

    pcg = sub.add_parser("cosign", help="Co-sign the notes ticked in Raintree's Draft Clinical Documents (batch sign-off)")
    pcg.add_argument("--recipe", required=True)
    pcg.add_argument("--mode", choices=["dry", "step", "run"], default="run",
                     help="dry: read the ticked notes only. step: ask before each note. run: one confirmation, then all.")
    pcg.add_argument("--ui-pipe", action="store_true", help=argparse.SUPPRESS)
    pcg.add_argument("--stop-file", help=argparse.SUPPRESS)
    pcg.add_argument("--pause-file", help=argparse.SUPPRESS)
    pcg.add_argument("--no-confirm", action="store_true", help=argparse.SUPPRESS)   # restarted by the window

    a = p.parse_args()
    if a.cmd == "diagnose":
        print("\n".join(diagnose(a.recipe)), flush=True)
        return
    if a.cmd == "ocr-test":
        try:
            rec = read_recipe(a.recipe) if a.recipe else None
        except Exception:
            rec = None
        sys.exit(ocr_selftest(rec))
    if a.cmd == "cue-server":
        cue_server(a.recipe, a.ignore_pid)
        return
    if a.cmd == "read-name":
        try:
            out = read_name_at(a.x, a.y, load_recipe(a.recipe))
        except Exception as e:  # reported as data, never logged (it could hold a patient name)
            out = {"ok": False, "reason": "error", "detail": str(e)[:200]}
        print(json.dumps(out), flush=True)
        return
    recipe = load_recipe(a.recipe)
    recipe["_dir"] = str(Path(a.recipe).resolve().parent)

    if a.cmd == "screen-check":
        print(json.dumps(screen_report(recipe)), flush=True)
        return
    if a.cmd == "self-check":
        print("\n".join(self_check(recipe, a.delay)), flush=True)
        return
    if a.cmd == "list-drafts":
        try:
            eng = Engine(recipe, {"sections": {}, "interventions": [], "post_charges": False}, "run", None)
            out = eng.list_drafts(None if str(a.days).lower() == "all" else int(a.days), a.letters)
        except Exception as e:  # reported as data, never logged (the list holds patient names)
            out = {"ok": False, "reason": "error", "detail": str(e)[:200]}
        print(json.dumps(out), flush=True)
        return

    if a.cmd == "inspect":
        inspect(recipe, a.dump, a.color)
        return

    if a.cmd == "cosign":
        # The only command that signs. It is separate from the note workflows, which never sign.
        emit = ui_pipe() if a.ui_pipe else None
        ask = lambda prompt: input(prompt)
        try:
            import cosign
            engine = Engine(recipe, {"sections": {}, "interventions": [], "post_charges": False}, a.mode, None)
            engine.stop_file = a.stop_file
            engine.pause_file = a.pause_file
            engine.emit = emit
            start_watchdog(engine, recipe, emit)
            # your rule (update 64): Co-Sign never hangs for more than a minute. If it freezes so hard that nothing
            # inside it can run, the freeze recorder writes where it was and ends it; the window then starts Co-Sign
            # again, which takes over from whatever Raintree is showing.
            WATCH.hang_exit = True
            WATCH.hang_after = 60
            WATCH.arm_hang()
            if getattr(a, "no_confirm", False):
                recipe.setdefault("settings", {}).setdefault("cosign", {})["confirm_first"] = False
            cosign.run_cosign(engine, sys.modules[__name__], a.mode, ask, lambda m: say(m), emit)
        except Abort as e:
            say(f"Co-Sign stopped: {e}")
            if emit:
                emit({"t": "cosign_done", "summary": f"Co-Sign didn't start: {e}", "cosigned": 0, "notsigned": 0,
                      "check": 0, "stopped": str(e)})
        except Exception as e:
            say(f"Co-Sign stopped: {e}")
            log.error("cosign stopped: %s", e)
            if emit:
                emit({"t": "cosign_done", "summary": f"Co-Sign stopped: {e}", "cosigned": 0, "notsigned": 0,
                      "check": 0, "stopped": str(e)})
        return

    if a.cmd == "batch":
        qfile = Path(a.queue or Path(a.recipe).resolve().parent / "queue.txt")
        raw = a.patients if a.patients else (qfile.read_text(encoding="utf-8") if qfile.exists() else "")
        rows, bad = parse_queue(raw, with_workflow=True, with_skips=True)
        patients = [(f, l) for f, l, _, _ in rows]
        workflows = [wf for _, _, wf, _ in rows]
        skips = [sk for _, _, _, sk in rows]
        if bad:
            sys.exit("Use first name and last initial for each patient. Fix: " + ", ".join(bad))
        if not patients:
            sys.exit("The queue is empty. Type names separated by commas, or add one per line to queue.txt.")
        on_status = None
        if a.ui_pipe:  # talk to the Autopilot window over stdin/stdout, one JSON object per line
            emit = ui_pipe()
            on_status = lambda i, st, msg: emit({"t": "status", "i": i, "s": st, "m": msg})
        engine = Engine(recipe, {"sections": {}, "interventions": [], "post_charges": bool(a.post_charges)},
                        a.mode, None)
        engine.stop_file = a.stop_file
        engine.pause_file = a.pause_file
        if a.ui_pipe:
            engine.on_step = lambda label: emit({"t": "step", "m": label})
            engine.emit = emit
        start_watchdog(engine, recipe, emit if a.ui_pipe else None)
        try:
            engine.charges_for_all = bool(a.post_charges)
            results = engine.run_queue(patients, on_status, workflows, skips)
            if not a.patients and a.mode != "dry" and qfile.exists():
                done = {pt for pt, ok, _ in results if ok}
                left = [f"{f} {i}" for f, i in patients if (f, i) not in done]
                qfile.write_text("\n".join(left) + ("\n" if left else ""), encoding="utf-8")
                say(f"\nqueue.txt now lists {len(left)} patient(s) still to do.")
        except Exception as e:
            say(f"\nStopped: {e}")
            log.error("batch stopped: %s", e)
        finally:
            try:
                import pyperclip
                pyperclip.copy("")
            except Exception:
                pass
        return

    note = load_note(a.note)
    patient = None
    needs_patient = any(st.get("action") in ("double_click_patient", "verify_patient")
                        for st in recipe.get("steps", []))
    if needs_patient:
        patient = parse_patient(a.patient or input("Patient (first name and last initial): "))
    engine = Engine(recipe, note, a.mode, patient)
    start_watchdog(engine, recipe, None)
    try:
        engine.run()
    except Abort as e:
        say(f"\n{e}")
        log.warning("aborted: %s", e)
    except Exception as e:  # pyautogui FailSafeException and anything unexpected
        say(f"\nStopped: {e}")
        log.error("stopped: %s", e)
    finally:
        try:
            import pyperclip
            pyperclip.copy("")
        except Exception:
            pass


if __name__ == "__main__":
    main()

"""
Co-Sign: batch sign-off of the notes you ticked in Raintree's Draft Clinical Documents list.

This is the only part of Autopilot that signs. It runs only when you choose Co-Sign on the bar and press the
plane, and only signs the notes you ticked yourself. The note workflows (1: Note, 2: Note + charges) never sign.

Update 50: it can take over at ANY point of a batch. It looks at the screen first and does what that screen needs:
  dashboard with notes ticked -> Sign Off Selected (after asking you once)
  Enter PIN / password box     -> types the PIN slowly (no click into the box), then Enter
  a note                       -> Save and Sign Off (scrolling the page to find the button if it is out of view)
  any pop-up                   -> Enter (Esc only if Enter doesn't close it)
  "Please wait"                -> waits
Every screen it sees and every action it takes goes into a step-by-step record, shown (and saved) only if the
batch doesn't finish cleanly.

What it does, in order (taken from the screen recording of a real batch):
  1. Reads the dashboard: the Sign tab count, and which rows are ticked (the blue arrow in the first column).
  2. Asks you once to confirm, then clicks Sign Off Selected.
  3. Types the PIN when Raintree shows Enter PIN, then Enter.
  4. For every note Raintree opens: clicks Save and Sign Off once. Every pop-up that follows (Alert, Prompt,
     messages) gets Enter. A note that won't sign (it is still showing after a pop-up, or nothing happens)
     gets Esc, so Raintree moves on to the next note. "Please wait" (Batch review & signOff) is just waited out.
  5. When the batch ends, reads the drafts list again to see which notes really left it.
  6. Reports: co-signed, not signed (with Raintree's reason when it gave one), and anything to check.

Never: Esc on the dashboard itself, Save and Sign Off twice on the same note, typing into anything but Raintree,
or any click other than Sign Off Selected, Save and Sign Off, the PIN box (only if typing didn't reach it) and
Raintree's own Sign tab (to refresh the list at the end).
"""
import re
from pathlib import Path
import sys
import time

DEFAULTS = {
    "pin": "1111",               # Raintree's sign-off PIN. Change it in settings.local.json > settings > cosign > pin
    "confirm_first": True,       # ask once in the Autopilot window before clicking Sign Off Selected
    "poll_seconds": 0.7,         # how often the screen is read
    "first_note_seconds": 60,    # after Sign Off Selected: how long to wait for the PIN or the first note
    "after_click_seconds": 30,   # a note still showing this long after Save and Sign Off (and the Enters): Esc
    "settle_seconds": 2.5,       # a note must still be showing this long (two reads) before Esc is pressed
    "popup_enters": 5,           # update 68 (your rule): Enter 5 times on a pop-up...
    "popup_escs": 2,             # ...then Esc 2 times
    "pin_wait_seconds": 15,
    "pin_key_gap": 0.35,         # seconds between the PIN's digits (your rule: type it slowly)      # after the PIN and Enter: how long Raintree may take to check it before retyping
    "resign_limit": 5,           # back on the dashboard with notes still ticked: Sign Off Selected again, at most this often
    "dash_settle_seconds": 3,    # ...after the dashboard has been showing this long
    "f10_presses": 2,            # a note in the standard view (no Save and Sign Off): F10 = Save, up to this many times
    "f10_wait_seconds": 4,       # ...this far apart
    "nosave_grace_seconds": 8,   # update 65: Save and Sign Off can appear a moment after the tabs: wait this long first
    "stuck_note_keys": ["enter", "enter", "f10", "f10", "enter"],   # (update 64; edition 64.1 uses "ladder")
    # edition 64.1: one recovery order for a screen that isn't moving on, each key once, 4 s apart; then, if the
    # same screen is still there a minute after it got stuck, Co-Sign restarts itself (the window starts it again)
    # update 65 (your rule): a screen Co-Sign doesn't recognise gets Enter, again and again, until Raintree is back
    # on the dashboard or the next note: no F10 there. After Save and Sign Off, Enter many times before F10/Esc.
    "ladder": {"note": ["enter"] * 8 + ["f10", "esc"], "note_nosave": ["enter", "enter", "esc"],
               "unknown": ["enter"] * 13, "busy": ["enter"]},
    "popup_streak_limit": 40,    # update 65: pop-ups in a row before stopping (alerts can come in long runs)
    "nosave_enters": 2,          # update 65: Enter presses on a note showing no Save and Sign Off, before F10
    "save_key": "alt+s",         # Save and Sign Off by its own shortcut (you confirmed Alt+S); "click" = the old way
    "park_mouse": True,          # after a click, move the mouse to an empty spot so no tooltip appears
    "counter_stuck_seconds": 60, # Raintree's "n of N" not moving for this long: restart
    "max_shots": 12,             # screenshots per batch (stalls, restarts, stops), kept 3 days
    "watch_minutes": 20,         # watch-only mode ends by itself after this long
    "stall_seconds": 4,          # any screen that hasn't moved on this long gets Enter (your rule, update 53)
    "stall_enters": 5,           # ...up to this many times on the same screen
    "busy_stall_seconds": 20,    # "Please wait" with nothing changing this long also gets Enter
    "busy_seconds": 60,          # "Please wait" this long with no change: stop and report
    "no_change_seconds": 60,     # a screen Autopilot doesn't recognise this long: stop and report
    "end_quiet_seconds": 10,     # the dashboard alone this long after the last note: the batch is over
    "item_seconds": 60,          # one note taking longer than this: Esc and move on
    "max_wait_seconds": 60,      # your rule (update 64): nothing waits longer than this, whatever a setting says
    "verify": True,              # read the drafts list at the end to check what really left it
    "max_list_pages": 15,
}

# ---------------------------------------------------------------- what Raintree shows (as read off the screen)

COSIGN_VERSION = "70"   # must match the window's update number (checked at start-up)
COSIGN_EDITION = "70"  # Co-Sign-only edition: tooltips, Alt+S, one recovery order, restarts, watch-only mode
HERE = __import__("pathlib").Path(__file__).resolve().parent
STATE_FILE = HERE / "cosign_state.json"   # a batch's note-by-note results, kept across automatic restarts
# The little hint Raintree shows when the mouse rests on a button ("Shortcut: Alt+S"). It is not a message:
# it is never answered (Enter there could press the button under it a second time).
HINT_RX = r"^\W*shortcut\b|\bshortcut\s*:\s*(alt|ctrl|shift|f\d)|^\W*shortcut\s+alt\b"
HINT_CLASS_RX = r"hint|tooltip|tooltips_class|ttip"

PIN_RX = (r"Enter\s*(your\s+)?(P[I1l|!]N|Password)|Signature\s+(P[I1l|!]N|Password)|Electronic\s+Signature|"
          r"^\W*(P[I1l|!]N|Password)\s*:?\W*$")   # (I is often read as 1, l or |)
BUSY_RX = r"Batch\s+review|Please\s+wait|\d+\s*%\s*Complete|Complete\s*\d+\s*%"
COUNTER_RX = re.compile(r"\b(\d{1,3})\s+of\s+(\d{1,3})\b", re.I)
SAVE_SIGN_RX = r"Save\s+and\s+Sign\s*-?\s*Off"
SAVE_LINE_RX = r"^\W*Save\s+(and|&)\s+Sign\s*-?\s*Off\W*$"   # the button on a line of its own: trusted anywhere
# a note is open (its tab row or its heading), whether or not Save and Sign Off is in view
NOTE_TAB_RX = r"\b(Histories|Subjective|Objective|Activities|Assessment|Goals|Plan|Charges)\b"
NOTE_HEAD_RX = r"Note\s+for\b|\bVisit\s*:"
SIGN_SELECTED_RX = r"Sign\s*-?\s*Off\s+Selected"
DRAFTS_RX = r"Draft\s+Clinical\s+Documents"
# Update 58: the dashboard is also known by its own heading, its side panel, its button and its tab row, so it is
# recognised even when the drafts heading is scrolled away or cut off (update 57 then took it for a note).
DASH_RX = r"Dashboard\s+for\b|Cosign\s+List\s+by\s+Group|" + SIGN_SELECTED_RX
DASH_TABS_RX = r"\b(RTConnect|Provider\s+Vi|Visit\s+Summ|Service\s+Tick|Case\s+Load)"
# Pop-up titles. The first kind win even over a note, because a note's own text never reads like this.
STRONG_TITLE_RX = r"Alert\s+For\b|Clinical\s+Concern|Mark\s*as\s+Read"
# One-word titles only count when no note is showing (a note could have "Information" as a heading).
WEAK_TITLE_RX = r"^\W*(Prompt|Warning|Error|Information|Confirm(ation)?|Message)\W*$"
TITLE_RX = STRONG_TITLE_RX + "|" + WEAK_TITLE_RX
# Weaker signs of a pop-up (a row of dialog buttons, an error sentence). Only used when no note is showing,
# because a note's activity table is full of "Yes".
BUTTON_ROW_RX = r"^\W*(Yes\s+No(\s+Cancel)?|OK(\s+Cancel)?|Continue|Yes|No)\W*$"
ERROR_RX = (r"cannot|can\s*not|can't|unable|failed|failure|not\s+allowed|invalid|\berror\b|validation|"
            r"hand-?\s?off|no\s+charges|is\s+locked|locked\s+by")
ALERT_RX = r"Alert\s+For|Clinical\s+Concern|Mark\s*as\s+Read"   # chart alerts: information, never a reason a note failed
DOC_RX = re.compile(r"(Daily\s+Note|Progress\s+Note|Re-?\s?Evaluation|Initial\s+Evaluation|Discharge(\s+Summary)?|"
                    r"Evaluation|Document\s+Cancel|Document\s+No\s+Show|Treatment\s+Note|Plan\s+of\s+Care)", re.I)
DATE_RX = re.compile(r"\b(\d{1,2})[-/.](\d{1,2})[-/.](\d{2,4})\b")
DESC_START = re.compile(r"^(Daily|Progress|Document|Initial|Re-?Eval|Re-?Evaluation|Evaluation|ASH|Discharge|Medical|"
                        r"Plan|Treatment|Visit|Note|Functional|Missed|Telehealth)$", re.I)
CASE_RX = re.compile(r"^[A-Z]{2}[0-9O]{2,4}[0-9OL]?$")


def _lines(words):
    out = {}
    for w in words:
        out.setdefault(w["line"], []).append(w)
    return [sorted(ws, key=lambda w: w["left"]) for ws in out.values()]


def _line_text(ws):
    return " ".join(w["text"] for w in ws)


def find(words, pattern):
    """Boxes where a phrase (regex) appears, line by line (the same as autopilot.find_phrases)."""
    rx = re.compile(pattern, re.I) if isinstance(pattern, str) else pattern
    hits = []
    for ws in _lines(words):
        text, spans = "", []
        for w in ws:
            if text:
                text += " "
            spans.append((len(text), len(text) + len(w["text"]), w))
            text += w["text"]
        for m in rx.finditer(text):
            sel = [w for a, b, w in spans if a < m.end() and b > m.start()]
            if sel:
                hits.append(_box(sel, m.group(0)))
    return hits


def _box(ws, text=None):
    l = min(w["left"] for w in ws); t = min(w["top"] for w in ws)
    r = max(w["right"] for w in ws); b = max(w["bottom"] for w in ws)
    return {"left": l, "top": t, "right": r, "bottom": b, "cx": (l + r) / 2, "cy": (t + b) / 2,
            "h": max(w["h"] for w in ws), "text": text if text is not None else " ".join(w["text"] for w in ws)}


def _fuzzy_save(words):
    """'Save and Sign Off' read slightly wrong ('Save and Sign 0ff', 'Saveand Sign Off')."""
    from difflib import SequenceMatcher
    hits = []
    for ws in _lines(words):
        t = re.sub(r"[^a-z]", "", _line_text(ws).lower().replace("0", "o"))
        if "saveandsign" in t or SequenceMatcher(None, t[-14:], "saveandsignoff").ratio() > 0.85:
            k = [w for w in ws if re.search(r"(?i)save|sign|off|and", w["text"])]
            if k:
                hits.append(_box(k))
    return hits


def _fuzzy_sign_selected(words):
    """'Sign Off Selected' read slightly wrong ('Sign 0ff Selected', 'SignOff Selected', 'Sign Of Selected')."""
    from difflib import SequenceMatcher
    hits = []
    for ws in _lines(words):
        t = re.sub(r"[^a-z]", "", _line_text(ws).lower().replace("0", "o").replace("1", "i").replace("|", "i"))
        if not t or "sel" not in t and "sign" not in t:
            continue
        best = max((SequenceMatcher(None, t[i:i + 15], "signoffselected").ratio() for i in range(max(1, len(t) - 14))),
                   default=0.0)
        if best >= 0.8:
            k = [w for w in ws if re.search(r"(?i)s[i1l|]gn|[o0]f|sel", w["text"])] or ws
            hits.append(_box(k))
    return hits


def norm_sig(text):
    """A pop-up's words with digits and punctuation removed: the same pop-up gives the same signature."""
    return re.sub(r"[^a-z]+", " ", (text or "").lower()).strip()[:160]


def clean_reason(text, names=()):
    """Raintree's message, safe for the log: no numbers (record numbers, dates) and no patient names."""
    t = re.sub(r"\d{3,}", "#", text or "")
    for n in names:
        if n and len(n) > 1:
            t = re.sub(r"(?i)\b" + re.escape(n) + r"\b", "…", t)
    t = re.sub(r"\s+", " ", t).strip()
    return t[:220]


def error_sentences(text):
    """Just the sentences of a message that say something went wrong:
    'Posting validation failed, cannot sign off. No charges found for posting.'"""
    t = re.sub(r"^\W*(Information|Warning|Error|Message|Confirm(ation)?|Prompt)\b\W*", "", (text or "").strip(), flags=re.I)
    keep = []
    for sent in re.split(r"(?<=[.!?])\s+", t):
        sent = re.sub(r"\s+(OK|Yes\s+No|Cancel|Continue)\W*$", "", sent.strip(), flags=re.I)
        if re.search(ERROR_RX, sent, re.I) and len(sent) < 200:
            keep.append(sent if sent.endswith((".", "!", "?")) else sent + ".")
        if len(keep) >= 3:
            break
    return " ".join(keep)


def read_counter(words, near=None):
    """'2 of 3' from the Batch review box: (2, 3), or None."""
    best = None
    for ws in _lines(words):
        m = COUNTER_RX.search(_line_text(ws))
        if not m:
            continue
        a, b = int(m.group(1)), int(m.group(2))
        if not (0 <= a <= b and b > 0):
            continue
        cy = sum(w["cy"] for w in ws) / len(ws)
        d = min((abs(cy - n["cy"]) for n in near), default=0) if near else 0
        if best is None or d < best[0]:
            best = (d, (a, b))
    if best and near and best[0] > 12 * max(n["h"] for n in near):
        return None
    return best[1] if best else None


UI_WORDS_RX = re.compile(r"^(OK|Cancel|Yes|No|Continue|Close|Exit|Save|Sign|Off|Selected|Submit|Next|Previous|Back|"
                         r"Print|Preview|Finalize|Approve|Review|Batch|Co-?Sign|Cosign|PIN|Password|User|ID|Enter|"
                         r"Alert|Prompt|Warning|Error|Information|Confirm|Message|Please|wait|Complete|Done|Dashboard|"
                         r"Draft|Clinical|Documents|Note|Daily|Progress|Evaluation|Discharge|Histories|Subjective|"
                         r"Objective|Activities|Assessment|Goals|Plan|Charges)$", re.I)


def ui_words(words, limit=40):
    """Which of Raintree's usual button and label words are on screen (a fixed list, so no patient text)."""
    seen = []
    for w in words:
        t = w["text"].strip(":.,()[]")
        if UI_WORDS_RX.match(t) and t.lower() not in [x.lower() for x in seen]:
            seen.append(t)
    return ", ".join(seen[:limit])


def _band(words, title, lines_below=22):
    """The words of an in-window pop-up: from its title down about 22 lines, roughly as wide as a dialog."""
    h = title["h"]
    return [w for w in words if title["top"] - 0.5 * h <= w["cy"] <= title["top"] + lines_below * h
            and title["left"] - 12 * h <= w["cx"] <= title["right"] + 45 * h]


def is_hint(p):
    """A tooltip-like window or text ("Shortcut: Alt+S"), not a message."""
    return bool(re.search(HINT_CLASS_RX, str(p.get("cls") or ""), re.I) or re.search(HINT_RX, str(p.get("text") or ""), re.I))


def drop_hint_lines(words):
    """Remove tooltip lines ("Shortcut: Alt+S") from what was read, so they're never taken for a pop-up."""
    bad = set()
    for ws in _lines(words):
        if re.search(HINT_RX, _line_text(ws), re.I):
            bad.update(id(w) for w in ws)
    return [w for w in words if id(w) not in bad] if bad else words


def classify(words, region, popups=()):
    """What Raintree is showing. Returns a dict with 'state' in
    pin | popup | busy | note | dashboard | unknown, plus the boxes and text that go with it.
    popups: Raintree's own extra windows [{'hwnd', 'rect': (l, t, r, b), 'text'}]."""
    words = drop_hint_lines(words)
    popups = [p for p in (popups or ()) if not is_hint(p)]
    l, t, w, h = region
    res = {"state": "unknown", "counter": None, "save": None, "sign_selected": None, "popup": None,
           "pin_label": None, "pin_field": None, "busy": False, "dashboard": False, "note_tabs": None}

    def inside(word, rect):
        return rect[0] <= word["cx"] <= rect[2] and rect[1] <= word["cy"] <= rect[3]

    saves = [b for b in find(words, SAVE_SIGN_RX) if b["cy"] >= t + 0.55 * h] or \
            [b for b in find(words, SAVE_LINE_RX) if b["cy"] >= t + 0.12 * h] or \
            [b for b in _fuzzy_save(words) if b["cy"] >= t + 0.55 * h]
    if saves:
        res["save"] = max(saves, key=lambda b: b["cy"])
    busy_hits = find(words, BUSY_RX)
    sel = find(words, SIGN_SELECTED_RX) or _fuzzy_sign_selected(words)
    if sel:
        res["sign_selected"] = max(sel, key=lambda b: b["cy"])
    dash_tabs = {re.sub(r"\s+", " ", m.group(1).lower())
                 for ws in _lines(words) for m in re.finditer(DASH_TABS_RX, _line_text(ws), re.I)}
    res["dashboard"] = bool(find(words, DRAFTS_RX) or find(words, DASH_RX) or len(dash_tabs) >= 2)

    # 1. Raintree's own extra windows
    real, pin_win, busy_win = [], None, None
    for p in popups or ():
        txt = (p.get("text") or "") + " " + " ".join(x["text"] for x in words if inside(x, p["rect"]))
        if re.search(SAVE_SIGN_RX, txt, re.I) or re.search(DRAFTS_RX, txt, re.I):
            continue        # a window holding the note (or the dashboard) is not a pop-up
        if re.search(PIN_RX, txt, re.I):
            pin_win = p
        elif re.search(BUSY_RX, txt, re.I) and not re.search(TITLE_RX + r"|\bOK\b|\bYes\b|\bContinue\b", txt, re.I | re.M):
            busy_win = p
        else:
            real.append(dict(p, text=txt.strip()))
    if busy_win is not None:
        res["busy"] = True
    if busy_hits:
        res["busy"] = True
        res["counter"] = read_counter(words, busy_hits)
    if real:
        p = real[-1]
        res.update(state="popup", popup={"kind": "window", "hwnd": p.get("hwnd"), "rect": p["rect"],
                                         "text": p["text"], "sig": ("w", p.get("hwnd"), norm_sig(p["text"]))})
        return res

    # 2. Enter PIN
    pins = find(words, PIN_RX)
    bad_pin = find(words, r"\b(invalid|incorrect|wrong)\b|not\s+valid|^\W*Error\W*$")
    if (pin_win is not None or pins) and bad_pin:
        # a message over the PIN box ("Invalid PIN"): answer the message first (Enter), then type again
        top = min(bad_pin, key=lambda b: b["cy"])
        band = _band(words, top)
        text = " ".join(_line_text(ws) for ws in sorted(_lines(band), key=lambda ws: ws[0]["cy"]))
        res.update(state="popup", popup={"kind": "text", "hwnd": None, "rect": None, "text": text,
                                         "sig": ("t", norm_sig(text[:120]))})
        return res
    if pin_win is not None or pins:
        res["state"] = "pin"
        title = pins[0] if pins else None
        labels = [x for x in words if re.match(r"^(P[I1L|!]N|PASSWORD)$", x["text"].strip(":").upper())
                  and not (title and abs(x["cy"] - title["cy"]) < 0.6 * title["h"])]
        if not labels and title and re.match(r"^\W*(P[I1l|!]N|Password)\W*$", title["text"], re.I):
            labels = [title]   # the box is only labelled "PIN:": that line is the label
        if labels:   # the PIN box is just under its label
            lab = min(labels, key=lambda b: b["cy"])
            res["pin_label"] = lab
            res["pin_field"] = (lab["left"] + 8 * lab["h"], lab["cy"] + 2.1 * lab["h"])
        else:        # label not read: the box sits a set distance under "User ID", or under the title
            uid = [b for b in find(words, r"User\s+ID") if not title or b["cy"] > title["cy"]]
            if uid:
                u = min(uid, key=lambda b: b["cy"])
                res["pin_field"] = (u["left"] + 8 * u["h"], u["cy"] + 8.8 * u["h"])
            elif title:
                res["pin_field"] = (title["left"] + 4 * title["h"], title["cy"] + 8.5 * title["h"])
        return res

    # 3. a pop-up drawn inside Raintree's window, recognised by its title
    titles = find(words, STRONG_TITLE_RX if res["save"] else TITLE_RX)
    if titles:
        title = min(titles, key=lambda b: b["cy"])
        band = _band(words, title)
        blines = sorted(_lines(band), key=lambda ws: sum(x["cy"] for x in ws) / len(ws))
        text = " ".join(_line_text(ws) for ws in blines)
        res.update(state="popup", popup={"kind": "text", "hwnd": None, "rect": None, "text": text,
                                         "sig": ("t", norm_sig(" ".join(_line_text(ws) for ws in blines[:6])))})
        return res

    # 4. Please wait
    if res["busy"]:
        res["state"] = "busy"
        return res

    # 5. a note with Save and Sign Off
    if res["save"]:
        res["state"] = "note"
        return res

    # 6. weaker signs of a pop-up (only when no note is showing)
    rows = [b for b in find(words, BUTTON_ROW_RX)
            if not res["dashboard"] or not _is_list_text(b, words)]
    if rows:
        row = min(rows, key=lambda b: b["cy"])
        text = " ".join(_line_text(ws) for ws in _lines(words) if abs(sum(x["cy"] for x in ws) / len(ws) - row["cy"]) < 8 * row["h"])
        res.update(state="popup", popup={"kind": "text", "hwnd": None, "rect": None, "text": text,
                                         "sig": ("t", norm_sig(text))})
        return res

    # 7. a note is open but Save and Sign Off isn't in view (scrolled, or cut off on a small screen)
    # update 65: rows by height (the reader can return a wide row of tabs in pieces)
    tab_lines = [ws for ws in _rows_by_y(words)
                 if len({m.lower() for m in re.findall(NOTE_TAB_RX, " ".join(x["text"] for x in ws), re.I)}) >= 3]
    if not res["dashboard"] and (tab_lines or find(words, NOTE_HEAD_RX)):
        res["state"] = "note_nosave"
        if tab_lines:
            res["note_tabs"] = _box(min(tab_lines, key=lambda ws: ws[0]["cy"]))
        return res

    if res["dashboard"]:
        res["state"] = "dashboard"
    return res


def _is_list_text(box, words):
    """A lone 'Yes' or 'No' that is really a cell in the dashboard list (it sits on a row with a date)."""
    for ws in _lines(words):
        cy = sum(x["cy"] for x in ws) / len(ws)
        if abs(cy - box["cy"]) < 0.6 * box["h"] and DATE_RX.search(_line_text(ws)):
            return True
    return False


# ---------------------------------------------------------------- the note on screen: who and what

def note_identity(words, region):
    """(last name, first name, date 'mm-dd-yy', document type) read from the top of the open note.
    Any part can be None when it isn't in view (the note may open scrolled down)."""
    l, t, w, h = region
    top = [x for x in words if x["cy"] <= t + 0.45 * h]
    text_lines = [_line_text(ws) for ws in _lines(top)]
    last = first = date = doc = None
    for s in text_lines:
        m = re.search(r"Name\s*:?\s*([A-Za-z][A-Za-z'\-]+)\s*,\s*([A-Za-z][A-Za-z'\-]+)", s)
        if m and not last:
            last, first = m.group(1), m.group(2)
        m = re.search(r"Visit\s*:?\s*(\d{1,2}[-/.]\d{1,2}[-/.]\d{2,4})", s)
        if m and not date:
            date = m.group(1)
    if not last:  # 'Kerr, Lincoln' on a line near the top, but never 'Wright, PTA' or 'Riccardi, DPT'
        for s in text_lines:
            m = re.search(r"(?:^|[:\s])([A-Z][a-z'\-]+),\s*([A-Z][a-z'\-]+)\b", s)
            if m:
                last, first = m.group(1), m.group(2)
                break
    if not date:
        for s in text_lines:
            for m in DATE_RX.finditer(s):
                if re.search(r"birth|DOB|onset|certif|period", s, re.I) or not _recent_year(m.group(3)):
                    continue   # update 65: a birth date (07-26-02) is never the visit date
                date = m.group(0)
                break
            if date:
                break
    for s in text_lines:
        m = DOC_RX.search(s)
        if m and re.search(r"therapy|note|evaluation", s, re.I):
            doc = re.sub(r"\s+", " ", m.group(1)).title()
            break
    return {"last": last, "first": first, "date": norm_date(date) if date else None, "doc": doc}


BOUNCED_FILE = Path(__file__).resolve().parent / "cosign_bounced.json"   # update 70; never shipped
BOUNCED_KEEP_DAYS = 14


class Bounced:
    """Notes Raintree brought back after Save and Sign Off, remembered between batches so the next batch can untick
    them before it starts. Only salted codes are stored (never names or dates in readable form). A note drops off
    the list once it is no longer in drafts (you signed it by hand) or after BOUNCED_KEEP_DAYS days."""

    def __init__(self, path=None, clock=time.time):
        self.path, self.clock = path or BOUNCED_FILE, clock
        try:
            self.d = __import__("json").loads(self.path.read_text(encoding="utf-8"))
        except Exception:
            self.d = {}
        if not self.d.get("salt"):
            self.d = {"salt": __import__("secrets").token_hex(8), "notes": {}}
        self.d.setdefault("notes", {})
        cut = self.clock() - BOUNCED_KEEP_DAYS * 86400
        self.d["notes"] = {k: v for k, v in self.d["notes"].items() if v.get("last_seen", 0) >= cut}

    def code(self, last, date):
        raw = f"{self.d['salt']}|{(last or '').strip().lower()}|{date or ''}"
        return "n-" + __import__("hashlib").sha1(raw.encode()).hexdigest()[:12]

    def add(self, last, date):
        if not last or not date:
            return
        c = self.code(last, date)
        e = self.d["notes"].setdefault(c, {"first_seen": self.clock(), "times": 0})
        e["times"] += 1
        e["last_seen"] = self.clock()
        self.save()

    def has(self, last, date):
        return bool(last and date) and self.code(last, date) in self.d["notes"]

    def keep_only(self, rows):
        """Forget notes no longer in drafts (signed by hand since)."""
        here = {self.code(r["last"], r["date"]) for r in rows}
        before = len(self.d["notes"])
        self.d["notes"] = {k: v for k, v in self.d["notes"].items() if k in here}
        if len(self.d["notes"]) != before:
            self.save()

    def save(self):
        try:
            self.path.write_text(__import__("json").dumps(self.d), encoding="utf-8")
        except Exception:
            pass


def _keys_said(keys):
    """['enter', 'enter', 'enter', 'f10'] -> 'Enter (3 times), F10' (update 65)."""
    out = []
    for k in keys:
        name = {"enter": "Enter", "f10": "F10", "esc": "Esc"}.get(k, k)
        if out and out[-1][0] == name:
            out[-1][1] += 1
        else:
            out.append([name, 1])
    return ", ".join(n + (f" ({c} times)" if c > 1 else "") for n, c in out)


def _recent_year(y):
    """A visit date's year: this year or last (a note in drafts is never years old)."""
    try:
        y = int(y) % 100
    except (TypeError, ValueError):
        return False
    d = (time.localtime().tm_year % 100 - y) % 100
    return d <= 1 or d == 99   # last year, this year, or next (just after New Year)


def norm_date(s):
    m = DATE_RX.search(s or "")
    if not m:
        return None
    y = int(m.group(3)) % 100
    return f"{int(m.group(1)):02d}-{int(m.group(2)):02d}-{y:02d}"


def page_words(words, region):
    """The note's words (not the button bar at the bottom), as a set: the same note reads alike, another note doesn't.
    On the recording the same note scored 0.55-0.82 against itself and 0.08-0.29 against the others."""
    l, t, w, h = region
    out = set()
    for x in words:
        if x["cy"] < t + 0.85 * h:
            k = re.sub(r"[^a-z]", "", x["text"].lower())
            if len(k) > 2:
                out.add(k)
    return out


def similarity(a, b):
    if not a or not b:
        return None
    return len(a & b) / len(a | b)


def id_key(ident):
    if not ident or not ident.get("last") or not ident.get("date"):
        return None
    return (ident["last"].lower(), ident["date"], (ident.get("doc") or "").lower())


# ---------------------------------------------------------------- the dashboard list

def list_columns(words):
    """(left edge of the list body, right limit) from the 'Draft Clinical Documents' heading and the
    'Close' column of the Signed Off list beside it."""
    heads = find(words, DRAFTS_RX)
    if not heads:
        return None, None
    head = min(heads, key=lambda b: b["cy"])
    closes = [x for x in words if x["text"].lower().startswith("close") and x["cx"] > head["right"]
              and head["cy"] < x["cy"] < head["cy"] + 4 * head["h"]]
    signed = find(words, r"Signed\s+Off")
    limit = None
    if closes:
        limit = min(c["left"] for c in closes) - 4
    elif signed:
        limit = min(s["left"] for s in signed if s["cx"] > head["right"]) - 4 if any(s["cx"] > head["right"] for s in signed) else None
    return head, limit


def draft_rows(words, img=None, img_origin=(0, 0)):
    """Rows of the Draft Clinical Documents list in view: [{date, name, first, last, doc, cy, checked}].
    checked is True/False when a screenshot is given (the blue arrow in the first column), else None."""
    head, limit = list_columns(words)
    if head is None:
        return []
    body = [x for x in words if x["top"] > head["bottom"] + 0.5 * head["h"] and (limit is None or x["right"] <= limit)]
    out = []
    for ws in _rows_by_y(body):
        dates = [x for x in ws if DATE_RX.fullmatch(x["text"].strip(".,:;|>"))]
        if not dates:
            continue
        d = dates[0]
        after = [x for x in ws if x["left"] > d["right"] - 1]
        name_ws = []
        for x in after:
            tx = x["text"].strip(".,|")
            if DESC_START.match(tx) or CASE_RX.match(tx):
                break
            if re.fullmatch(r"[A-Za-z][A-Za-z'\-]*", tx):
                name_ws.append(tx)
            if len(name_ws) >= 4:
                break
        rest = " ".join(x["text"] for x in after)
        m = DOC_RX.search(rest)
        doc = re.sub(r"\s+", " ", m.group(1)).title() if m else None
        if len(name_ws) < 2:
            continue
        row = {"date": norm_date(d["text"]), "name": " ".join(name_ws), "first": name_ws[0], "last": name_ws[-1],
               "doc": doc, "cy": d["cy"], "h": d["h"], "date_left": d["left"], "checked": None}
        if img is not None:
            row["checked"] = row_is_checked(img, d, img_origin)
        out.append(row)
    return out


def _rows_by_y(words):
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


def row_is_checked(img, date_box, origin=(0, 0)):
    """Is the row ticked? Raintree draws a blue arrow in the first column of a ticked row; an unticked row's
    box is empty. Measured on the real screen recording: about 17% blue pixels when ticked, 0% when not."""
    ox, oy = origin
    hh = date_box["h"]
    x0, x1 = int(date_box["left"] - 3.0 * hh - ox), int(date_box["left"] - 0.8 * hh - ox)
    y0, y1 = int(date_box["cy"] - 0.45 * hh - oy), int(date_box["cy"] + 0.45 * hh - oy)
    x0, y0 = max(0, x0), max(0, y0)
    x1, y1 = min(img.width, x1), min(img.height, y1)
    if x1 - x0 < 3 or y1 - y0 < 3:
        return None
    px = img.crop((x0, y0, x1, y1)).convert("RGB").getdata()
    n = sum(1 for r, g, b in px if b - r > 45 and r < 150 and g < 175 and b > 90)
    return n / max(1, len(px)) > 0.05


def tab_count(words, rx):
    for b in find(words, rx):
        m = re.search(r"\(\s*(\d+)\s*\)", b["text"])
        if m:
            return int(m.group(1))
    return None


def sign_tab_count(words):
    return tab_count(words, r"\(\s*\d+\s*\)\s*Sign")


def open_tasks_count(words):
    return tab_count(words, r"\(\s*\d+\s*\)\s*Open")


def short_label(first, last):
    if first and last:
        return f"{first} {last[0]}"
    return last or first or "?"


class Abort(Exception):
    pass


# ---------------------------------------------------------------- the batch itself

class Restart(BaseException):
    """Co-Sign ends so the window starts it again (never caught as an ordinary problem)."""


class Stalled(Exception):
    """The 1-minute rule: whatever Co-Sign was in the middle of took too long; the main loop looks again."""


class Item:
    def __init__(self, n):
        self.n = n                  # 1, 2, 3 ... in the order Raintree opened them
        self.ident = {}
        self.key = None
        self.clicked_at = None      # when Save and Sign Off was clicked (once, never twice)
        self.note_gone = False      # the note closed after the click (Raintree moved on)
        self.saw_popup = False      # a pop-up came after the click
        self.progress = False       # the Batch review counter reached this note after the click
        self.escaped = 0            # Esc presses on this note
        self.skipped = False        # you chose Skip (Ask-me mode)
        self.reasons = []           # what Raintree said (cleaned)
        self.result = None          # cosigned | notsigned | check
        self.why = ""
        self.started = None
        self.same_since = None      # the same note has been showing again since this time
        self.page = None            # the note's words when Save and Sign Off was clicked (or F10 pressed)
        self.f10 = 0                # F10 (Save) presses on this note (update 59)
        self.f10_at = None
        self.esc_at = None

    @property
    def clicked(self):
        return self.clicked_at is not None

    def names(self):
        return [self.ident.get("first"), self.ident.get("last")]


class CoSign:
    """io: the hands that touch Raintree (see EngineIO below; the tests use a pretend Raintree).
    ask(prompt) -> answer, log(text), emit(dict) for the Autopilot window (or None)."""

    def __init__(self, io, cfg=None, mode="run", ask=None, log=print, emit=None):
        self.io = io
        self.cfg = dict(DEFAULTS, **(cfg or {}))
        self.mode = mode
        self.ask = ask or (lambda p: "")
        self.log = log
        self.emit = emit or (lambda obj: None)
        self.items = []
        self.item = None
        self.snapshot = []
        self.counts_before = {}
        self.counts_after = {}
        self.total = None           # M in Raintree's "N of M"
        self.counter = None
        self.popup_tries = {}
        self.pin_tries = 0
        self.stopped = None         # why the batch stopped early, if it did
        self._paused = 0.0
        self._last_beat = 0.0
        self.save_spot = None       # where Save and Sign Off was last found (it is always in the same place)
        self.popup_streak = 0
        self.user_stopped = False
        self.verified = False
        self.still_in_drafts = []   # ticked rows still in the drafts list after the batch
        self.left_drafts = []       # ticked rows that left it
        self.took_over = False      # started in the middle of a batch (not from the dashboard)
        cap = float(self.cfg.get("max_wait_seconds", 60) or 60)
        for k, v in list(self.cfg.items()):
            if k.endswith("_seconds") and k != "max_wait_seconds" and isinstance(v, (int, float)) and v > cap:
                self.cfg[k] = cap
        self._last_progress = None  # when something was last recorded (the 1-minute rule inside Co-Sign)
        self._in_loop = False
        self.resigns = 0            # times Sign Off Selected was pressed again after Raintree came back early
        self.dash_checked = False
        self.last_left = None
        self.stall = {"page": None, "state": None, "since": 0.0, "enters": 0, "counter": None}
        self.trail_last = None
        self.scrolls = 0

    # ---- time that doesn't count while you have Autopilot paused
    def now(self):
        return self.io.now() - self._paused

    def guard(self):
        """Stop / pause / Esc checks. Time spent paused is not counted against any limit. Update 64 (your rule):
        if nothing has been recorded for a minute while the batch runs, whatever Co-Sign was doing is dropped
        (with where it was in the record) and it looks at the screen again."""
        self._paused += self.io.failsafe() or 0.0
        now = self.io.now()
        if now - self._last_beat > 5:
            self._last_beat = now
            self.emit({"t": "beat"})
        if self._last_progress is None:
            self._last_progress = now
        if self._in_loop and now - self._last_progress > float(self.cfg.get("max_wait_seconds", 60)):
            import traceback
            where = " <- ".join(f"{fr.name} line {fr.lineno}" for fr in reversed(traceback.extract_stack()[-6:-1]))
            self._last_progress = now
            raise Stalled(f"nothing happened for a minute (in {where})")

    def wait(self, s):
        self.io.sleep(s)
        self.guard()

    def look(self):
        self.guard()
        scr = self.read_screen()
        res = classify(scr["words"], scr["region"], scr.get("popups", ()))
        res["words"], res["region"], res["fg_ok"] = scr["words"], scr["region"], scr.get("fg_ok", True)
        res["img"], res["img_origin"] = scr.get("img"), scr.get("img_origin", scr["region"][:2])
        boxes = scr.get("pin_boxes") or []
        res["pin_boxes"] = boxes
        if boxes:
            b = boxes[-1]
            res["pin_field"] = ((b["rect"][0] + b["rect"][2]) / 2, (b["rect"][1] + b["rect"][3]) / 2)
            pop = res.get("popup") or {}
            ptext = pop.get("text") or ""
            prect = pop.get("rect")
            inside = (prect is not None and prect[0] <= res["pin_field"][0] <= prect[2]
                      and prect[1] <= res["pin_field"][1] <= prect[3])
            an_error = bool(re.search(ERROR_RX + r"|incorrect|wrong|not\s+valid", ptext, re.I))
            if res["state"] in ("unknown", "dashboard", "busy") or (
                    res["state"] == "popup" and not an_error and (pop.get("kind") == "text" or inside)):
                # a password box is showing: it's the PIN box, however (or whether) its title was read.
                # (A message such as "Invalid PIN" over it is still answered first, with Enter.)
                res["state"] = "pin"
                res["popup"] = None
        return res

    def step(self, text):
        self.emit({"t": "step", "m": text})

    def remember_names(self):
        """Every patient name Co-Sign has read, so the saved copy of the report and autopilot.log use initials."""
        parts = []
        for r in self.snapshot:
            parts += [r.get("first"), r.get("last")]
        for i in self.items:
            parts += [(i.ident or {}).get("first"), (i.ident or {}).get("last")]
        parts += list(getattr(self, "watch_names", []))
        parts = [p for p in parts if p and len(p) > 1]
        f = getattr(self.io, "private", None)
        if f:
            try:
                f(*parts)
            except Exception:
                pass
        return parts

    def masked(self, text):
        parts = sorted(set(self.remember_names()), key=len, reverse=True)
        if not parts:
            return text
        rx = r"\b(" + "|".join(re.escape(p) for p in parts) + r")\b"
        return re.sub(rx, lambda m: m.group(0)[0] + ".", text, flags=re.I)

    def read_screen(self):
        """One picture of Raintree. Update 63: if reading fails (Raintree too busy to answer, e.g. right after Save and
        Sign Off on an Evaluation), wait and read again, for up to about a minute, instead of ending the batch."""
        tries, first = 0, None
        while True:
            try:
                scr = self.io.look()
                if tries:
                    self.detail(f"screen readable again after {tries} failed read(s)")
                return scr
            except Abort:
                raise
            except Exception as e:
                tries += 1
                first = first or f"{type(e).__name__}: {str(e)[:90]}"
                if tries == 1:
                    self.detail(f"couldn't read the screen (Raintree busy?): {first}. Waiting and trying again.")
                    self.step("Co-Sign: Raintree is busy, waiting")
                if tries >= self.cfg.get("read_retries", 30):
                    raise Abort(f"Raintree didn't answer for about a minute ({first}). Check what it is showing, "
                                "then press the plane: Co-Sign takes over.")
                self.wait(2.0)
                self.guard()

    def detail(self, text):
        """One line for the step-by-step record (shown only if the batch doesn't finish cleanly)."""
        stamp = time.strftime("%H:%M:%S")
        self._last_progress = self.io.now()
        self.emit({"t": "detail", "m": f"{stamp}  co-sign: {text}"})

    def describe(self, scr):
        """What is on screen, in Raintree's own labels only."""
        d = getattr(self.io, "describe", None)
        if d:
            try:
                return d(scr["words"])
            except Exception:
                pass
        return scr["state"]

    def seen(self, scr):
        """Record each new screen once (not every poll)."""
        key = (scr["state"], (scr["popup"] or {}).get("sig"), scr["counter"])
        if key != self.trail_last:
            self.trail_last = key
            bits = [scr["state"]]
            if scr["counter"]:
                bits.append(f"{scr['counter'][0]} of {scr['counter'][1]}")
            if scr["popup"]:
                bits.append(f"pop-up ({scr['popup']['kind']}): {norm_sig(scr['popup'].get('text') or '')[:60]}")
            self.detail("screen: " + ", ".join(bits))

    STATE_WORDS = {"note": "a note with Save and Sign Off", "note_nosave": "a note (Save and Sign Off out of view)",
                   "popup": "a pop-up", "pin": "the PIN box", "busy": "'Please wait'",
                   "dashboard": "the dashboard", "unknown": "a screen Autopilot doesn't recognise"}

    # ---- 1. before anything is clicked
    def take_over(self, first, started):
        """Start in the middle of a batch: no list to read and nothing to confirm (the batch is already
        under way); just do what the screen needs, the same as any other moment of a batch."""
        self.took_over = True
        what = self.STATE_WORDS.get(first["state"], first["state"])
        self.log(f"Co-Sign: taking over the batch already under way (Raintree is showing {what}).")
        self.step(f"Co-Sign: taking over ({what})")
        if first["state"] == "note":
            # the note may be in the middle of saving (Save and Sign Off clicked by hand): look again first,
            # so it is never clicked twice
            self.wait(self.cfg["settle_seconds"])
        try:
            self.loop()
        except Abort as e:
            self.stopped = str(e)
            self.user_stopped = bool(re.match(r"Stopped(:| from| by you)", str(e)))
            self.log(f"Co-Sign stopped: {e}")
        except Exception as e:
            self.stopped = f"Unexpected problem: {e}"
            self.log(f"Co-Sign stopped: {self.stopped}")
        finally:
            self.finish_item()
        return self.report(started)

    def read_dashboard(self, first=None):
        scr = first or self.look()
        if scr["state"] != "dashboard":
            what = {"note": "a note is open", "popup": "a pop-up is showing", "pin": "Raintree is asking for the PIN",
                    "busy": "Raintree is busy"}.get(scr["state"], "the dashboard isn't showing")
            raise Abort(f"Co-Sign starts from the dashboard's Sign tab, with the notes to co-sign ticked. Right now {what}.")
        self.counts_before = {"sign": sign_tab_count(scr["words"]), "open_tasks": open_tasks_count(scr["words"])}
        rows = self.read_whole_list(with_ticks=True, first=scr)
        self.snapshot = [r for r in rows if r.get("checked")]
        self.remember_names()
        return self.find_sign_selected()

    def read_whole_list(self, with_ticks=False, first=None):
        """Every row of the drafts list: from the top, a page at a time, until it stops moving. Only the mouse
        wheel is used over the list, which changes nothing."""
        scr = first or self.look()
        head, _ = list_columns(scr["words"])
        rows = {}

        def add(s):
            new = 0
            for r in draft_rows(s["words"], s["img"] if with_ticks else None, s["img_origin"]):
                k = (r["name"].lower(), r["date"], (r["doc"] or "").lower(), r.get("checked"))
                kk = (r["name"].lower(), r["date"], (r["doc"] or "").lower())
                if kk not in rows:
                    rows[kk] = r
                    new += 1
                elif r.get("checked") and not rows[kk].get("checked"):
                    rows[kk] = r
            return new
        add(scr)
        if head is None or not hasattr(self.io, "wheel"):
            return list(rows.values())
        spot = (head["cx"], head["bottom"] + 8 * head["h"])
        sig = None
        for _ in range(4):  # to the top
            self.io.wheel(*spot, 20)
            self.wait(0.4)
        quiet = 0
        for _ in range(self.cfg["max_list_pages"]):
            s = self.look()
            if s["state"] != "dashboard":
                break
            new = add(s)
            now_sig = tuple(sorted((r["name"], r["date"]) for r in draft_rows(s["words"])))
            if now_sig == sig:
                break
            sig = now_sig
            quiet = 0 if new else quiet + 1
            if quiet >= 2:
                break
            self.io.wheel(*spot, -3)
            self.wait(0.7)
        return list(rows.values())

    def find_sign_selected(self):
        """Sign Off Selected sits under the list and can be cut off at the bottom of a small screen: scroll the
        page down until it shows (the wheel changes nothing). The wheel goes over the page's own headings, never
        over the list itself (that would just scroll the list)."""
        for attempt in range(6):
            scr = self.look()
            if scr["sign_selected"]:
                if attempt:
                    self.detail(f"Sign Off Selected found after scrolling the page {attempt} time(s)")
                return scr["sign_selected"]
            btn = None
            if hasattr(self.io, "find_button"):
                try:
                    btn = self.io.find_button(SIGN_SELECTED_RX)
                except Exception:
                    btn = None
            if btn:
                l, t, w, h = scr["region"]
                if l <= btn["cx"] <= l + w and t <= btn["cy"] <= t + h - 4:
                    self.detail(f"Sign Off Selected found through Windows (the text reader didn't read it) "
                                f"at {btn['cx']:.0f},{btn['cy']:.0f}")
                    return btn
                self.detail("Sign Off Selected exists (Windows knows it) but is below the visible part of the window")
            if attempt == 0:
                self.detail(f"Sign Off Selected not read on screen; Raintree words seen: {ui_words(scr['words']) or 'none'}")
            if not hasattr(self.io, "wheel"):
                return None
            spots = []
            head, _ = list_columns(scr["words"])
            if head is not None:
                spots.append((head["cx"], head["cy"]))
            for rx in (r"Dashboard\s+for\b", DRAFTS_RX):
                hit = find(scr["words"], rx)
                if hit:
                    spots.append((hit[0]["cx"], hit[0]["cy"]))
            l, t, w, h = scr["region"]
            spots.append((l + 0.5 * w, t + 0.97 * h))   # the very bottom edge of the window
            x, y = spots[attempt % len(spots)]
            self.io.wheel(x, y, -10)
            self.detail(f"Sign Off Selected not in view: scrolled the page down ({attempt + 1} of 6)")
            self.wait(0.7)
        return None

    def ticked_left(self):
        """How many notes are still ticked in the drafts list (reading it changes nothing)."""
        try:
            return sum(1 for r in self.read_whole_list(with_ticks=True) if r.get("checked"))
        except Exception:
            return 0

    def resign(self, scr):
        """Back on the dashboard in the middle of a batch with notes still ticked: Raintree stopped the batch
        early, so Sign Off Selected is pressed again (no question: the batch was already confirmed or started by
        you). At most resign_limit times, and only while the number of ticked notes keeps going down."""
        if self.mode == "dry" or self.resigns >= self.cfg["resign_limit"]:
            return False
        left = self.ticked_left()
        if not left:
            self.detail("back on the dashboard: no notes ticked any more")
            return False
        if self.last_left is not None and left >= self.last_left:
            self.detail(f"back on the dashboard: still {left} ticked note(s), no fewer than last time: stopping here")
            return False
        if self.untick_review(scr):
            left = self.ticked_left()
            if not left:
                self.detail("back on the dashboard: only notes saved for review were still ticked")
                return False
        btn = self.find_sign_selected()
        if not btn:
            raise Abort(f"Back on the dashboard with {left} note(s) still ticked, but Sign Off Selected couldn't be found "
                        "even after scrolling. Press it by hand, then the plane.")
        self.resigns += 1
        self.last_left = left
        self.io.click(btn["cx"], btn["cy"])
        self.log(f"Back on the dashboard with {left} note(s) still ticked: clicked Sign Off Selected again.")
        self.detail(f"back on the dashboard, {left} still ticked: clicked Sign Off Selected again "
                    f"({self.resigns} of {self.cfg['resign_limit']})")
        self.pin_tries = 0
        self.wait(1.5)
        return True

    # ---- 2. the batch
    # ---- watch-only mode (edition 64.1): you sign, Co-Sign only records
    WOULD = {"pin": "type the PIN slowly, then Enter", "popup": "Enter (Esc only if Enter doesn't close it)",
             "note": "Alt+S (Save and Sign Off)", "note_nosave": "F10 (Save)", "busy": "wait (Enter after 20 s)",
             "dashboard": "check what's still ticked; Sign Off Selected if any", "unknown": "Enter after 4 s"}

    def watch(self, started):
        """Records every screen and what Co-Sign would press there, while you sign by hand. Presses nothing.
        Screenshots of each new kind of screen (failure_shots, kept 3 days). Ends after watch_minutes, or when its
        window is closed or Ctrl+C is pressed in it."""
        self.io.watch_only = True
        limit = float(self.cfg.get("watch_minutes", 20)) * 60
        self.cfg["max_shots"] = 30
        last_key, screens = None, 0
        self.detail(f"watch only (edition {COSIGN_EDITION}): Co-Sign presses nothing. Sign the notes yourself.")
        try:
            while self.now() - started < limit:
                scr = self.read_screen()
                scr = dict(classify(scr["words"], scr["region"], scr.get("popups", ())), words=scr["words"],
                           region=scr["region"])
                st = scr["state"]
                if st in ("note", "note_nosave"):
                    try:
                        ident = note_identity(scr["words"], scr["region"])
                        self.watch_names = getattr(self, "watch_names", []) + [ident.get("first"), ident.get("last")]
                    except Exception:
                        pass
                key = (st, (scr["popup"] or {}).get("sig"), scr["counter"])
                if key != last_key:
                    last_key = key
                    screens += 1
                    bits = [self.STATE_WORDS.get(st, st)]
                    if scr["counter"]:
                        bits.append(f"{scr['counter'][0]} of {scr['counter'][1]}")
                    if scr["popup"]:
                        bits.append(f"pop-up ({scr['popup']['kind']}): {norm_sig(scr['popup'].get('text') or '')[:60]}")
                    self.detail("screen: " + ", ".join(bits) + f" -> Co-Sign would: {self.WOULD.get(st, '?')}")
                    if st == "unknown":
                        self.detail(f"  Raintree words on it: {ui_words(scr['words']) or 'none of the usual ones'}")
                    self.snap(f"watch {st}")
                self.wait(1.0)
        except KeyboardInterrupt:
            self.detail("watch ended (Ctrl+C)")
        text = (f"Co-Sign watch only: {screens} screen(s) recorded in {(self.now() - started) / 60:.1f} minutes. "
                "Nothing was pressed.")
        self.emit({"t": "cosign_done", "summary": text, "summary_masked": text, "cosigned": 0, "notsigned": 0,
                   "check": 0, "stopped": ""})
        return {"summary": text}

    def preflight(self):
        """Edition 64.1: checks before anything is pressed. Stops only for what would make the batch go wrong."""
        ap = getattr(self.io, "ap", None)
        notes = []
        if ap is not None and str(getattr(ap, "APP_VERSION", COSIGN_VERSION)) != COSIGN_VERSION:
            raise Abort(f"Co-Sign (update {COSIGN_VERSION}) and the rest of Autopilot (update {ap.APP_VERSION}) are "
                        "from different updates. Extract the ZIP again and choose 'Replace the files'.")
        if not str(self.cfg.get("pin") or ""):
            raise Abort("No PIN is set (settings > cosign > pin).")
        try:
            if ap is not None:
                cover = ap.autopilot_cover_rects()
                region = self.io.active_region() if hasattr(self.io, "active_region") else None
                if cover and region:
                    l, t, w, h = region
                    if ap.overlaps_rects((l, t, l + w, t + h), cover):
                        notes.append("the Autopilot bar is over Raintree and couldn't be hidden from screen reading: "
                                     "anything under it is ignored")
                main, pid = self.io.eng.rt_main()
                big = [x for x in ap.process_windows(pid) if (x[2][2] - x[2][0]) * (x[2][3] - x[2][1]) > 400000] if pid else []
                if len(big) > 1:
                    notes.append(f"Raintree has {len(big)} big windows open: Co-Sign reads whichever is in front")
        except Exception:
            pass
        self.detail(f"pre-flight: edition {COSIGN_EDITION}, PIN set, Raintree found"
                    + ("; " + "; ".join(notes) if notes else ""))

    def run(self):
        started = self.now()
        self.load_state(restarted=not self.cfg.get("confirm_first", True))
        if self.mode == "watch":
            return self.watch(started)
        try:
            self.preflight()
            first = self.look()
            for _ in range(6):   # Raintree may be between screens: give it a few seconds to settle
                if first["state"] != "unknown":
                    break
                self.wait(1.5)
                first = self.look()
            self.detail(f"start: Raintree is showing {self.STATE_WORDS.get(first['state'], first['state'])} "
                        f"({self.describe(first)})")
            if first["state"] not in ("dashboard",):
                return self.take_over(first, started)
            btn = self.read_dashboard(first)
            pre = self.untick_bounced(first)
            if pre:
                btn = self.read_dashboard()
            listing = "; ".join(f"{short_label(r['first'], r['last'])} {r['date']} {r['doc'] or ''}".strip() for r in self.snapshot)
            n = len(self.snapshot)
            self.log(f"Co-Sign: {n} ticked note(s) seen in the drafts list. Sign tab count {self.counts_before.get('sign')}.")
            if not btn:
                shot = getattr(self.io, "screenshot", lambda label: None)("cosign no Sign Off Selected")
                if shot:
                    self.detail(f"screenshot: {shot}")
                raise Abort("Couldn't find the Sign Off Selected button under the drafts list (not by reading the "
                            "screen, and not through Windows). Press it by hand, then the plane: Co-Sign takes over.")
            if self.mode == "dry":
                self.stopped = (f"Test only: found Sign Off Selected and {n} ticked note(s)"
                                + (f": {listing}" if listing else "") + ". Nothing was clicked.")
                return self.report(started)
            if self.cfg.get("confirm_first", True):
                seen = (f"I can see {n} ticked: {listing}." if n else
                        "I can't see any ticked notes in the list. Only go ahead if you ticked some further down.")
                if pre:
                    seen += (f"\n(I unticked {pre} note(s) that Raintree sent back last time: they're listed for "
                             "review. Sign those by hand.)")
                ans = self.ask(f"Co-sign the notes ticked in Raintree?\n{seen}\n"
                               "Any ticked notes I can't see are included too.\n\ny = co-sign them, q = cancel").strip().lower()
                if ans not in ("y", "yes", ""):
                    self.stopped = "Cancelled before anything was clicked."
                    return self.report(started)
            self.io.click(btn["cx"], btn["cy"])
            self.log("Clicked Sign Off Selected.")
            self.detail("clicked Sign Off Selected")
            self.step("Co-Sign: waiting for Raintree")
            self.loop()
        except Abort as e:
            self.stopped = str(e)
            self.user_stopped = bool(re.match(r"Stopped(:| from| by you)", str(e)))
            self.log(f"Co-Sign stopped: {e}")
        except Exception as e:   # never end without a report
            self.stopped = f"Unexpected problem: {e}"
            self.log(f"Co-Sign stopped: {self.stopped}")
        finally:
            self.finish_item()
        self.name_by_order()
        if self.items and self.snapshot and self.cfg.get("verify", True) and not self.user_stopped:
            try:
                self.verify()
            except Abort as e:
                self.log(f"Couldn't check the drafts list at the end: {e}")
            except Exception as e:  # the check is a bonus: never lose the report over it
                self.log(f"Couldn't check the drafts list at the end: {e}")
        return self.report(started)

    def loop(self):
        cfg = self.cfg
        t0 = self.now()
        last_change, last_state, busy_since, quiet_since = t0, None, None, None
        last_counter = None
        unknown_told = False
        self._in_loop = True
        self._last_progress = self.now()
        while True:
            try:
                scr = self.look()
                st = scr["state"]
                now = self.now()
                self.seen(scr)
                if st == "popup" and (scr["popup"] or {}).get("sig") != getattr(self, "_last_pop_sig", None):
                    self._last_pop_sig = (scr["popup"] or {}).get("sig")
                    if getattr(self, "_ctr", None):
                        self._ctr_at = now   # update 65: clearing a new alert is progress, even if "n of N" waits
                if scr["counter"]:
                    if scr["counter"] != getattr(self, "_ctr", None):
                        self._ctr, self._ctr_at = scr["counter"], now
                    elif st != "dashboard" and now - self._ctr_at > float(cfg.get("counter_stuck_seconds", 60)):
                        self.request_restart(f"Raintree's batch counter stayed at {scr['counter'][0]} of "
                                             f"{scr['counter'][1]} for a minute")
                if st != "note_nosave":
                    self.scrolls = 0
                if st != "dashboard":
                    self.dash_checked = False
                self.track_stall(scr, now)
                if self.stalled_enter(scr, now):
                    continue
                if st != last_state or scr["counter"] != last_counter:
                    last_change = now
                    last_state, last_counter = st, scr["counter"]
                if scr["counter"]:
                    self.counter = scr["counter"]
                    self.total = scr["counter"][1]
                    it = self.item
                    if it and (it.clicked or it.f10) and scr["counter"][0] >= it.n:
                        it.progress = True
                it = self.item
                if it and (it.clicked or it.escaped or it.f10) and not scr["save"] and (scr["dashboard"] or scr["busy"]):
                    it.note_gone = True     # the note closed: Raintree moved on
                if self.total and len(self.items) > self.total + 2:
                    raise Abort("More notes opened than Raintree's batch had in it. Stopped to be safe.")

                self.popup_streak = self.popup_streak + 1 if st == "popup" else 0
                if self.popup_streak > int(cfg.get("popup_streak_limit", 40)):
                    raise Abort("Raintree kept showing pop-ups without moving on. Check it by hand.")
                if st == "pin":
                    quiet_since = None
                    self.enter_pin(scr)
                elif st == "popup":
                    quiet_since = None
                    self.answer_popup(scr)
                elif st == "busy":
                    quiet_since = None
                    busy_since = busy_since or now
                    if now - last_change > cfg["busy_seconds"]:
                        raise Abort("Raintree kept saying 'Please wait' for %d minutes without moving on." % (cfg["busy_seconds"] // 60))
                    if self.counter:
                        self.step(f"Co-Sign {self.counter[0]} of {self.counter[1]}: Raintree is working")
                elif st == "note":
                    quiet_since = None
                    busy_since = None
                    self.on_note(scr)
                elif st == "note_nosave":
                    quiet_since = None
                    busy_since = None
                    self.find_save(scr, now - last_change)
                elif st == "dashboard":
                    busy_since = None
                    quiet_since = quiet_since or now
                    if (self.items or self.took_over) and not self.dash_checked \
                            and now - quiet_since >= cfg["dash_settle_seconds"]:
                        self.dash_checked = True          # once per visit to the dashboard
                        went = self.resign(scr)
                    else:
                        went = False
                    if went:
                        self.finish_item()
                        quiet_since = None
                        t0 = self.now()
                        continue
                    if not self.items and self.took_over:
                        if now - quiet_since >= cfg["end_quiet_seconds"]:
                            self.log("Back on the dashboard: the batch is over.")
                            return
                    elif not self.items:
                        if now - t0 > cfg["first_note_seconds"]:
                            if self.pin_tries:
                                raise Abort("The PIN was typed, but no note opened. Raintree may not have accepted it.")
                            raise Abort("Raintree didn't start the sign-off after Sign Off Selected was clicked "
                                        "(no PIN box and no note). Were any notes ticked?")
                    else:
                        need = cfg["end_quiet_seconds"]
                        if self.total and len(self.items) < self.total:
                            need = max(need, 25)
                        if now - quiet_since >= need:
                            self.log("Back on the dashboard: the batch is over.")
                            return
                else:
                    quiet_since = None
                    if not unknown_told and now - last_change > 10:
                        unknown_told = True   # say so, rather than waiting silently
                        self.step("Co-Sign: waiting - can't tell what Raintree is showing")
                        self.detail(f"unrecognised screen for 10s: {self.describe(scr)}; "
                                    f"Raintree words on it: {ui_words(scr['words']) or 'none of the usual ones'}")
                        shot = getattr(self.io, "screenshot", lambda label: None)("cosign unrecognised screen")
                        if shot:
                            self.detail(f"screenshot: {shot}")
                    # update 65: only when the SAME unrecognised screen stays (each Enter that brings a new one is progress)
                    if now - max(last_change, self.stall["since"]) > cfg["no_change_seconds"]:
                        raise Abort("Raintree showed a screen Autopilot didn't recognise for %d seconds, even after "
                                    "pressing Enter again and again." % cfg["no_change_seconds"])
                self.wait(cfg["poll_seconds"])

        # ---- your rule: a screen that doesn't progress gets Enter
            except Abort:
                raise
            except Exception as e:   # update 63: one failed moment (Raintree busy) is waited out, not the end
                import traceback
                where = " <- ".join(f"{fr.name} line {fr.lineno}" for fr in reversed(traceback.extract_tb(e.__traceback__)[-3:]))
                now_err = self.now()
                self._loop_errors = [t for t in getattr(self, "_loop_errors", []) if now_err - t < 90] + [now_err]
                self.detail(f"problem ({type(e).__name__}: {str(e)[:80]}) in {where}: waiting and looking again")
                if len(self._loop_errors) >= self.cfg.get("loop_error_limit", 15):
                    raise Abort(f"Raintree kept failing to answer ({type(e).__name__}). Check what it is showing, "
                                "then press the plane: Co-Sign takes over.")
                self.wait(2.0)
    def track_stall(self, scr, now):
        """Remember how long the same screen has been showing (same kind of screen, same words)."""
        page = page_words(scr["words"], scr["region"])
        st = self.stall
        ident = None
        if scr["state"] in ("note", "note_nosave"):
            try:
                ident = id_key(note_identity(scr["words"], scr["region"]))
            except Exception:
                ident = None
        if ident and st.get("ident") and ident != st.get("ident"):
            same = False   # another note (same template, different patient/date): it moved on
        else:
            same = (st["page"] is not None and scr["state"] == st["state"] and scr["counter"] == st["counter"]
                and (similarity(st["page"], page) or 0.0) >= self.cfg.get("stall_same_page", 0.6))
        # (update 63: 0.6, not 0.85: two readings of the same page differ a little, and at 0.85 a busy screen kept
        # looking "changed", so the Enter/F10 rule never fired)
        if not same:
            self.stall = {"page": page, "state": scr["state"], "since": now, "enters": 0, "counter": scr["counter"],
                          "ident": ident}
        elif ident and not st.get("ident"):
            st["ident"] = ident
        return now - self.stall["since"]

    def stalled_enter(self, scr, now):
        """Edition 64.1: one recovery order for a screen that isn't moving on, each key once, 4 s apart:
        a note after Save and Sign Off: Enter, F10, Esc; a note in the standard view (after its F10s and
        scrolling): Enter, Esc; an unrecognised screen: Enter, F10, Enter; "Please wait": Enter (after 20 s).
        Never on the dashboard or the PIN box; pop-ups are answered separately (Enter first).
        If the same screen is still there a minute after it got stuck, Co-Sign restarts. Returns True if it pressed."""
        st, cfg = scr["state"], self.cfg
        it = self.item
        if st in ("dashboard", "pin", "popup"):
            return False
        stuck_for = now - self.stall["since"]
        if st in ("note", "note_nosave") and it is not None and it.escaped:
            # the whole order has been used on this note (Esc is the last step): only the restart is left,
            # except when the button was never on screen at all (restarting can't make it appear)
            if st == "note_nosave" and not it.clicked and stuck_for >= 20:
                raise Abort("A note is open, but Save and Sign Off isn't on screen (even after F10, scrolling, Enter "
                            "and Esc). Is the Raintree window big enough to show the whole note? Sign this one by hand.")
            if stuck_for >= float(cfg.get("max_wait_seconds", 60)):
                self.request_restart("the note stayed open after Save and Sign Off, Enter, F10 and Esc")
            return False
        if st == "note" and not (it and it.clicked):
            return False            # Save and Sign Off comes first
        if st in ("note", "note_nosave") and it and it.key and self.stall.get("ident") and self.stall["ident"] != it.key:
            return False            # a different note is showing: it gets its own Save and Sign Off first
        if st == "note_nosave" and (self.scrolls < 4 or (it and not it.clicked and it.f10 < cfg["f10_presses"])):
            return False            # F10 and scrolling come first there
        ladder = (cfg.get("ladder") or {}).get(st) or ["enter"]
        n = self.stall["enters"]
        if n >= len(ladder):
            if st == "note_nosave" and stuck_for >= 20:
                # restarting can't make a missing button appear: say so (edition 64.1)
                raise Abort("A note is open, but Save and Sign Off isn't on screen (even after F10, scrolling, Enter "
                            "and Esc). Is the Raintree window big enough to show the whole note? Sign this one by hand.")
            if stuck_for >= float(cfg.get("max_wait_seconds", 60)):
                self.request_restart(f"{self.STATE_WORDS.get(st, st)} didn't move on for a minute, even after "
                                     + _keys_said(ladder))
            return False
        wait_for = cfg["busy_stall_seconds"] if st == "busy" else cfg["stall_seconds"]
        if stuck_for < wait_for * (n + 1):
            return False
        if n == 0:
            self.snap(f"cosign stuck {st}")
        key = ladder[n]
        self.stall["enters"] = n + 1
        label = {"enter": "Enter", "f10": "F10 (Save)", "esc": "Esc"}.get(key, key)
        self.detail(f"no progress for {stuck_for:.0f}s on {self.STATE_WORDS.get(st, st)}: {label} "
                    f"({n + 1} of {len(ladder)})")
        self.log(f"  no progress on {self.STATE_WORDS.get(st, st)}: {label} ({n + 1} of {len(ladder)})")
        if key == "esc" and st in ("note", "note_nosave"):
            if it is not None:
                it.reasons.append("Didn't move on after Save and Sign Off, Enter and F10")
            self.press_esc(scr, it, "Enter and F10 didn't move it on")
            return True
        if not self.io.focus_main():
            self.detail("Raintree wasn't in front: nothing pressed")
            return False
        self.io.key(key)
        if key == "f10" and it is not None:
            it.f10 += 1
            it.f10_at = now
        self.wait(1.5)
        return True

    # ---- restarting itself, and screenshots (edition 64.1)
    def snap(self, label):
        """A screenshot for the record (failure_shots, kept 3 days), at most max_shots per batch."""
        self._shots = getattr(self, "_shots", 0)
        if self._shots >= int(self.cfg.get("max_shots", 12)):
            return None
        shot = getattr(self.io, "screenshot", lambda l: None)(label)
        if shot:
            self._shots += 1
            self.detail(f"screenshot: {shot}")
        return shot

    def request_restart(self, why):
        """Your 1-minute rule: something stayed stuck. Save this batch's results so far, then end so the window
        starts Co-Sign again (it takes over from whatever Raintree shows, and adds these results to its report)."""
        self.snap("cosign restart")
        it = self.item
        if it is not None and not it.result:
            it.reasons.append("Co-Sign restarted while this note was open")
        self.finish_item()
        self.detail(f"restarting Co-Sign: {why}")
        self.restarts_so_far = getattr(self, "restarts_so_far", 0) + 1
        self.save_state()
        for row in self.result_rows():
            self.emit(dict(row, t="cosign_item", label_masked=self.masked(row.get("label", ""))))
        self.emit({"t": "cosign_restart", "why": why})
        raise Restart(why)

    def save_state(self):
        """This batch's note-by-note results so far, so a restarted Co-Sign reports the whole batch."""
        if getattr(self, "_reported", False):
            return      # the batch is over and its report is out: nothing to carry over
        try:
            rows = [r for r in getattr(self, "earlier_rows", []) if not r.get("hidden")] + [
                {"label": self.label(i), "label_masked": self.masked(self.label(i)), "result": i.result,
                 "why": i.why} for i in self.items if i.result and not getattr(i, "hidden", False)]
            STATE_FILE.write_text(__import__("json").dumps({
                "review": [list(k) for k in getattr(self, "review_keys", set())],
                "time": time.time(), "rows": rows, "total": self.total,
                "restarts": getattr(self, "restarts_so_far", 0)}), encoding="utf-8")
        except Exception:
            pass

    def load_state(self, restarted):
        """At the start: a restarted Co-Sign picks up the results of the parts before it; a new batch starts clean."""
        self.earlier_rows, self.restarts_so_far = [], 0
        try:
            if restarted and STATE_FILE.exists() and time.time() - STATE_FILE.stat().st_mtime < 900:
                d = __import__("json").loads(STATE_FILE.read_text(encoding="utf-8"))
                self.earlier_rows = d.get("rows", [])
                self.review_keys = {tuple(k) for k in d.get("review", [])}   # update 68: still saved for review
                self.restarts_so_far = int(d.get("restarts", 0))
                self.total = self.total or d.get("total")
            elif STATE_FILE.exists():
                STATE_FILE.unlink()
        except Exception:
            self.earlier_rows = []

    # ---- a note whose Save and Sign Off is out of view
    def find_save(self, scr, still_for):
        """A note in the standard view (its tabs showing, no Save and Sign Off). Your rule (update 59): F10 saves it,
        so F10 first (up to 2 presses, a few seconds apart). Only if that doesn't move it on: scroll the page to
        look for Save and Sign Off (the wheel changes nothing), then the stuck-note keys, then stop and say so."""
        it, page = self.note_item(scr)
        now = self.now()
        # Update 65: wait before deciding a note has no Save and Sign Off. Raintree draws the tabs before the
        # button bar, so a note caught in that moment was given F10, saved unsigned, and left in drafts (16 of
        # the 20 "Check" results; the same notes signed fine on the next try).
        if not it.clicked and not it.f10:
            it.nosave_since = getattr(it, "nosave_since", None) or now
            grace = float(self.cfg.get("nosave_grace_seconds", 8))
            if now - it.nosave_since < grace:
                if not getattr(it, "nosave_told", False):
                    it.nosave_told = True
                    self.detail(f"note {it.n}: tabs showing, Save and Sign Off not yet: waiting up to {grace:.0f}s")
                return
        if not it.clicked and not it.f10 and getattr(it, "nosave_enters", 0) < int(self.cfg.get("nosave_enters", 2)):
            if not self.io.focus_main():
                return
            it.nosave_enters = getattr(it, "nosave_enters", 0) + 1
            self.io.key("enter")    # update 65 (your rule): Enter first; an alert may be hiding Save and Sign Off
            self.detail(f"note {it.n}: still no Save and Sign Off: Enter ({it.nosave_enters} of "
                        f"{self.cfg.get('nosave_enters', 2)}) in case a pop-up is in the way")
            self.wait(2.5)
            return
        if not it.clicked and it.f10 < self.cfg["f10_presses"] and \
                (it.f10_at is None or now - it.f10_at >= self.cfg["f10_wait_seconds"]):
            if not self.io.focus_main():
                self.detail("note in the standard view, but Raintree wasn't in front: F10 not pressed")
                return
            self.io.key("f10")
            it.f10 += 1
            it.f10_at = now
            it.page = page
            tot = f" of {self.total}" if self.total else ""
            self.step(f"Co-Sign {it.n}{tot}: F10 (Save)")
            self.log(f"Note {it.n}{tot}: opened in the standard view, pressed F10 (Save).")
            self.detail(f"note {it.n}{tot} in the standard view (no Save and Sign Off): F10 ({it.f10} of {self.cfg['f10_presses']})")
            self.wait(2.0)
            return
        if not it.clicked and it.f10 and it.f10_at is not None and now - it.f10_at < self.cfg["f10_wait_seconds"]:
            return   # give the last F10 time to work
        if self.scrolls < 4 and hasattr(self.io, "wheel"):
            self.scrolls += 1
            tabs = scr.get("note_tabs")
            l, t, w, h = scr["region"]
            x, y = (tabs["cx"], tabs["cy"]) if tabs else (l + 0.5 * w, t + 0.25 * h)
            self.io.wheel(x, y, -10)
            self.detail(f"note open, Save and Sign Off not in view: scrolled the page down ({self.scrolls} of 4)")
            self.wait(0.8)
            return
        if still_for > 20 and self.stall["enters"] >= self.cfg["stall_enters"]:
            raise Abort("A note is open, but Save and Sign Off isn't on screen (even after scrolling and Enter). "
                        "Is the Raintree window big enough to show the whole note? Sign this one by hand.")

    # ---- the PIN
    def enter_pin(self, scr):
        """Type the PIN slowly, one digit at a time, then Enter. Update 56 (your rule): never click into the PIN
        box and never press select-all there; either one opens an extra box in the field. Raintree already puts
        the cursor in the PIN box, so only Raintree is brought to the front first (without clicking)."""
        self.pin_tries += 1
        if self.pin_tries > 3:
            self.press_esc(scr, None, "the PIN wasn't accepted", allow_without_item=True)
            raise Abort("Raintree kept asking for the PIN (3 tries). Check the PIN in your settings "
                        "(settings > cosign > pin), or type it by hand and press the plane again.")
        pin = str(self.cfg.get("pin") or "")
        if not pin:
            raise Abort("No PIN is set (settings > cosign > pin).")
        boxes = scr.get("pin_boxes") or []
        box = boxes[-1] if boxes else None
        top = box.get("top") if box else None
        in_front = getattr(self.io, "raintree_in_front", lambda: False)()
        ok = in_front or (self.io.focus_window(top) if top and hasattr(self.io, "focus_window") else False)
        if not ok and not self.io.focus_main():
            raise Abort("Another program is in front of Raintree, so the PIN wasn't typed.")
        self.wait(0.4)
        gap = float(self.cfg.get("pin_key_gap", 0.35))
        self.io.type_text(pin, gap)
        self.wait(0.5)
        got = self.io.field_length(box["hwnd"]) if box and hasattr(self.io, "field_length") else None
        self.io.key("enter")
        self.log(f"Typed the PIN ({len(pin)} digits, slowly) and pressed Enter.")
        self.detail(f"PIN try {self.pin_tries}: typed the PIN one digit at a time (no click)"
                    + (f"; the box held {got} character(s)" if got is not None else "") + ", pressed Enter")
        # Update 55: Raintree takes a few seconds to check a PIN (about 4 s on your record), and the PIN box stays
        # on screen meanwhile. Update 51-54 looked again after 2 s, still saw the box, and typed the PIN again into
        # a box Raintree was still checking. Now it waits for the box to go away (up to 15 s) before retyping,
        # unless Raintree shows a message first (e.g. "Invalid PIN"), which the main loop answers with Enter.
        t0 = self.now()
        while True:
            self.wait(1.5)
            again = self.look()
            if again["state"] != "pin":
                self.detail(f"PIN box gone after {self.now() - t0:.0f}s ({self.STATE_WORDS.get(again['state'], again['state'])})")
                return
            if self.now() - t0 >= self.cfg["pin_wait_seconds"]:
                self.detail(f"PIN box still showing {self.now() - t0:.0f}s after Enter: taking that as not accepted")
                return

    # ---- pop-ups: Enter, and Esc only if Enter doesn't close it
    def answer_popup(self, scr):
        p = scr["popup"]
        it = self.item
        names = it.names() if it else []
        sig = p["sig"]
        tries = self.popup_tries.get(sig, 0) + 1
        self.popup_tries = {sig: tries}   # forget older pop-ups: only the one in front counts
        text = p.get("text") or ""
        kind = ("alert" if re.search(r"alert", text, re.I) else "prompt" if re.search(r"prompt", text, re.I) else "message")
        if it and it.clicked:
            it.saw_popup = True
            if not re.search(ALERT_RX, text, re.I):
                r = clean_reason(error_sentences(text), names)
                if r and r not in it.reasons:
                    it.reasons.append(r)
        if p["kind"] == "window":
            ok = self.io.focus_window(p["hwnd"])
        else:
            ok = self.io.focus_main()
        if not ok:
            self.detail("pop-up seen, but Raintree wasn't in front: waiting")
            if tries > 4:
                raise Abort("Another program stayed in front of Raintree, so its pop-up couldn't be answered.")
            self.wait(1.0)
            return
        enters = self.cfg["popup_enters"]
        if tries <= enters:
            self.io.key("enter")
            self.log(f"  pop-up ({kind}): Enter")
            self.detail(f"pop-up ({kind}, {p['kind']}): Enter")
        elif tries <= enters + int(self.cfg.get("popup_escs", 2)):
            self.io.key("esc")
            self.log(f"  pop-up ({kind}) didn't close with Enter: Esc")
            self.detail(f"pop-up ({kind}) didn't close with Enter: Esc")
        else:
            raise Abort(f"A Raintree pop-up ({kind}) wouldn't close with Enter (5 times) or Esc (2 times). Close it by hand.")
        self.wait(1.2)

    # ---- a note: Save and Sign Off once, or Esc if it won't sign
    def note_item(self, scr):
        """This note's record (a new one when Raintree has moved on to another note). Clicks nothing."""
        ident = note_identity(scr["words"], scr["region"])
        key = id_key(ident)
        page = page_words(scr["words"], scr["region"])
        it = self.item
        if it is None or ((it.clicked or it.escaped or it.f10) and self.is_new_note(it, key, page)):
            if it is not None:
                if it.f10 or (it.clicked and not it.escaped):
                    it.note_gone = True   # another note opened after Save and Sign Off (or F10): Raintree moved on
                self.finish_item()
            it = self.item = Item(len(self.items) + 1)
            it.started = self.now()
            self.items.append(it)
            self.pin_tries = 0
        if key and not it.key:
            it.key, it.ident = key, ident
            self.remember_names()
        elif not it.ident and any(ident.values()):
            it.ident = ident
        return it, page

    def on_note(self, scr):
        cfg = self.cfg
        ident = note_identity(scr["words"], scr["region"])
        key = id_key(ident)
        page = page_words(scr["words"], scr["region"])
        it = self.item
        if it is None or ((it.clicked or it.escaped or it.f10) and self.is_new_note(it, key, page)):
            if it is not None:
                if it.f10 or (it.clicked and not it.escaped):
                    it.note_gone = True   # another note opened after Save and Sign Off (or F10): Raintree moved on
                self.finish_item()
            it = self.item = Item(len(self.items) + 1)
            it.started = self.now()
            self.items.append(it)
            self.pin_tries = 0
        if key and not it.key:
            it.key, it.ident = key, ident
            self.remember_names()
        elif not it.ident and any(ident.values()):
            it.ident = ident
        if it.key and not it.clicked and not it.escaped and self.came_back(it, scr):
            return
        if scr["save"]:
            self.save_spot = (scr["save"]["cx"], scr["save"]["cy"])
        tot = f" of {self.total}" if self.total else ""
        if not it.clicked and not it.escaped:
            what = " ".join(x for x in (ident.get("date"), ident.get("doc")) if x) or "this note"
            if self.mode == "step":
                ans = self.ask(f"Co-sign note {it.n}{tot} ({what}, {short_label(ident.get('first'), ident.get('last'))})?\n"
                               "Enter = do it, s = skip, q = quit").strip().lower()
                if ans == "q":
                    raise Abort("Stopped by you.")
                if ans == "s":
                    it.skipped = True
                    it.reasons.append("Skipped by you")
                    self.press_esc(scr, it, "you chose Skip")
                    return
                scr = self.look()            # the screen may have changed while you decided
                if scr["state"] != "note":
                    return
            self.step(f"Co-Sign {it.n}{tot}: Save and Sign Off")
            how = self.press_save(scr)
            it.clicked_at = self.now()
            it.page = page
            it.same_since = None
            self.log(f"Note {it.n}{tot}: Save and Sign Off ({how}).")
            self.detail(f"note {it.n}{tot}: Save and Sign Off ({how})")
            self.wait(1.5)
            return
        # Save and Sign Off was already clicked on this note (or Esc pressed), and the note is still here
        now = self.now()
        it.same_since = it.same_since or now
        if now - it.same_since < cfg["settle_seconds"]:
            return                      # look again before doing anything
        # Edition 64.1: nothing more here. A note that stays put after Save and Sign Off gets the one recovery
        # order (Enter, F10, Esc: see stalled_enter), then Co-Sign restarts itself after a minute. (The separate
        # Esc rules of earlier updates, which could press Esc twice and stop the batch, are gone.)
        return

    REVIEW_WHY = ("Saved for review: Raintree brought this note back after Save and Sign Off, so it did not sign. "
                  "It was left (Esc) and unticked. Open it and sign it by hand.")

    def came_back(self, it, scr):
        """Update 68 (your rule): a note that comes up a 2nd time in one batch is not tried again. Its earlier
        Save and Sign Off didn't sign it, so it is left (Esc), saved for review (one "Check" line in Results), and
        unticked on the dashboard so Raintree stops bringing it back. Returns True if it pressed Esc here."""
        if getattr(it, "repeat_checked", False):
            return False
        it.repeat_checked = True
        before = [i for i in self.items if i is not it and i.key == it.key]
        lab = self.label(it)
        earlier = [r for r in getattr(self, "earlier_rows", []) if r.get("label") == lab]
        if not before and not earlier:
            return False
        for i in before:
            i.hidden = True                     # one line per note: this attempt carries the result
        for r in earlier:
            r["hidden"] = True
        it.review = True
        it.skipped = True
        self.review_keys = getattr(self, "review_keys", set()) | {it.key}
        if self.mode != "dry":
            try:
                Bounced().add((it.ident or {}).get("last") or it.key[0], it.key[1])
            except Exception:
                pass
        self.detail(f"note {it.n}: came up a 2nd time in this batch (its Save and Sign Off didn't sign it): "
                    "Esc, saved for review, to be unticked")
        self.log(f"Note {it.n}: Raintree brought it back after Save and Sign Off. Left for review.")
        self.round_trips = getattr(self, "round_trips", 0) + 1
        if self.round_trips > int(self.cfg.get("round_trip_limit", 6)):
            raise Abort("Raintree keeps bringing back notes instead of signing them. Those notes are saved for review "
                        "in Results: open one by hand to see what Raintree wants.")
        self.save_state()
        self.press_esc(scr, it, "came back after Save and Sign Off: saved for review")
        return True

    def untick_bounced(self, scr):
        """Update 70: before the batch, untick the notes Raintree brought back in an earlier batch, so a known
        problem note never starts a loop. They are listed in Results for review."""
        if self.mode == "dry":
            return 0
        try:
            b = Bounced()
        except Exception:
            return 0
        rows = list(self.snapshot)
        try:
            b.keep_only(self.read_whole_list(with_ticks=False, first=scr))
        except Exception:
            pass
        hits = [r for r in rows if b.has(r["last"], r["date"])]
        if not hits:
            return 0
        keys = {(r["last"].lower(), r["date"], (r["doc"] or "").lower()) for r in hits}
        saved = getattr(self, "review_keys", set())
        self.review_keys = saved | keys
        done = self.untick_review(self.look())
        self.review_keys = saved | keys     # still saved for review if they come up anyway
        for r in hits:
            self.earlier_rows = list(getattr(self, "earlier_rows", [])) + [{
                "label": self.row_label(r), "label_masked": self.masked(self.row_label(r)), "result": "check",
                "why": ("Saved for review: Raintree sent this note back in an earlier batch, so it was unticked "
                        "before this one started. Open it and sign it by hand.")}]
        self.log(f"Unticked {done} of {len(hits)} note(s) that Raintree sent back in an earlier batch.")
        return done

    def untick_review(self, scr):
        """Untick the notes saved for review, so Sign Off Selected doesn't take them again. Each click is checked:
        a row only counts as unticked once its tick is seen gone."""
        keys = getattr(self, "review_keys", set())
        if not keys or self.mode == "dry":
            return 0
        done = 0
        head0, _ = list_columns(scr["words"])
        if head0 is not None and hasattr(self.io, "wheel"):
            for _ in range(4):   # start at the top of the list
                self.io.wheel(head0["cx"], head0["bottom"] + 8 * head0["h"], 20)
                self.wait(0.4)
        sig = None
        for _page in range(self.cfg["max_list_pages"]):
            s = self.look()
            if s["state"] != "dashboard":
                break
            now_sig = tuple(sorted((r["name"], r["date"]) for r in draft_rows(s["words"])))
            if now_sig == sig:
                break   # the bottom of the list
            sig = now_sig
            for r in draft_rows(s["words"], s["img"], s["img_origin"]):
                if not r.get("checked") or not any(
                        k[0] == r["last"].lower() and k[1] == r["date"] and (not k[2] or not r["doc"] or
                                                                         k[2].split()[0] == r["doc"].lower().split()[0])
                        for k in keys):
                    continue
                x = r["date_left"] - 1.9 * r["h"]
                self.io.click(x, r["cy"])
                self.wait(0.8)
                again = self.look()
                same = [q for q in draft_rows(again["words"], again["img"], again["img_origin"])
                        if q["last"] == r["last"] and q["date"] == r["date"] and abs(q["cy"] - r["cy"]) < r["h"]]
                if same and same[0].get("checked") is False:
                    done += 1
                    self.detail(f"unticked a note saved for review ({r['first'][:1]}. {r['last'][:1]}., {r['date']})")
                else:
                    self.detail(f"clicked the tick of a note saved for review ({r['date']}), but it still looks ticked")
            head, _ = list_columns(s["words"])
            if head is None or not hasattr(self.io, "wheel"):
                break
            self.io.wheel(head["cx"], head["bottom"] + 8 * head["h"], -3)
            self.wait(0.7)
        if done:
            self.log(f"Unticked {done} note(s) saved for review.")
        return done

    def press_save(self, scr):
        """Save and Sign Off, once per note: by its shortcut Alt+S (no mouse, so no tooltip and no hunting for the
        button), or by clicking the button if the key can't go to Raintree. Edition 64.1."""
        if str(self.cfg.get("save_key", "alt+s")).lower() == "alt+s" and self.io.focus_main():
            self.io.key("alt_s")
            return "Alt+S"
        self.io.click(scr["save"]["cx"], scr["save"]["cy"])
        return "clicked the button"

    def is_new_note(self, it, key, page=None):
        """Is the note on screen a different one from this item's? Its name and date when they can be read;
        otherwise how alike the two pages read; otherwise whether the note closed in between."""
        if it.key and key:
            return key != it.key
        sim = similarity(it.page, page)
        if sim is not None and sim < 0.35:
            return True
        if sim is not None and sim >= 0.45:
            return False
        return it.note_gone

    def press_esc(self, scr, it, why, allow_without_item=False):
        """Esc leaves a note that won't sign, and Raintree moves on to the next one. Never on the dashboard."""
        again = self.look()
        if again["state"] == "dashboard" or (again["state"] not in ("note", "note_nosave", "popup", "pin")):
            return False                # it moved on by itself: nothing to press
        if again["state"] == "note" and it is not None and it.clicked and self.is_new_note(
                it, id_key(note_identity(again["words"], again["region"])), page_words(again["words"], again["region"])):
            return False                # a different note: it did move on
        if not self.io.focus_main():
            raise Abort("Another program is in front of Raintree, so Esc wasn't pressed.")
        self.io.key("esc")
        if it is not None:
            it.escaped += 1
            it.esc_at = self.now()
            it.same_since = None
            self.log(f"Note {it.n}: Esc ({why}). Moving on to the next note.")
            self.detail(f"note {it.n}: Esc ({why})")
        self.wait(1.5)
        return True

    def finish_item(self):
        self._finish_item()
        self.save_state()

    def _finish_item(self):
        it = self.item
        if it is None or it.result:
            return
        if getattr(it, "review", False):
            it.result, it.why = "check", self.REVIEW_WHY
        elif it.skipped:
            it.result, it.why = "notsigned", "Skipped by you. Left in drafts."
        elif it.escaped:
            own = {"Took too long", "Nothing happened after Save and Sign Off",
                   "Didn't move on after Save and Sign Off, Enter and F10", "Co-Sign restarted while this note was open"}
            said = [r for r in it.reasons if r not in own]
            mine = [r for r in it.reasons if r in own and r not in ("Took too long", "Nothing happened after Save and Sign Off")]
            if said:
                it.result, it.why = "notsigned", ("Raintree said: " + "; ".join(said) + ". Left in drafts (Esc)."
                                                  + (" " + "; ".join(mine) + "." if mine else ""))
            elif mine:
                it.result, it.why = "notsigned", ("; ".join(mine) + ", so Esc moved on. Left in drafts: "
                                                  "check it and sign it by hand.")
            elif "Nothing happened after Save and Sign Off" in it.reasons:
                it.result, it.why = "notsigned", "Nothing happened after Save and Sign Off, so Esc moved on. Left in drafts."
            else:
                it.result, it.why = "notsigned", "It wouldn't sign, so Esc moved on. Left in drafts."
        elif it.f10 and not it.clicked:
            if it.note_gone or it.progress:
                it.result, it.why = "check", ("Opened in the standard view (no Save and Sign Off), so it was saved with "
                                              "F10 and Raintree moved on. Check that it is signed.")
            else:
                it.result, it.why = "check", "Opened in the standard view; F10 (Save) was pressed but it didn't move on."
        elif it.clicked and (it.note_gone or it.progress):
            own = {"Co-Sign restarted while this note was open", "Took too long",
                   "Nothing happened after Save and Sign Off"}
            said = [r for r in it.reasons if r not in own]
            mine = [r for r in it.reasons if r in own]
            if said:
                it.result, it.why = "check", "Signed, but Raintree said: " + "; ".join(said)
            elif mine:   # update 65: Autopilot's own notes are not "Raintree said"
                it.result, it.why = "check", "Raintree moved on after Save and Sign Off, but " + \
                    "; ".join(m if m.startswith("Co-Sign") else m[0].lower() + m[1:] for m in mine) + ". Check that it is signed."
            else:
                it.result, it.why = "cosigned", ""
        elif it.clicked:
            it.result, it.why = "check", "Save and Sign Off was clicked, but the batch stopped before Raintree moved on."
        else:
            it.result, it.why = "notsigned", "The batch stopped before this note was signed."
        self.item = None

    def name_by_order(self):
        """A note that opened scrolled down shows no name. Raintree works down the ticked list from the top, so the
        Nth note is the Nth ticked row, but only trust that when the counts agree and every name that was read
        sits in its expected place."""
        snap, items = self.snapshot, self.items
        if not snap or len(snap) != len(items) or (self.total and self.total != len(snap)):
            return
        for i, r in zip(items, snap):
            last = (i.ident or {}).get("last")
            if last and (last.lower() != r["last"].lower() or (i.ident.get("date") and i.ident["date"] != r["date"])):
                return
        for i, r in zip(items, snap):
            if not (i.ident or {}).get("last"):
                i.ident = {"first": r["first"], "last": r["last"], "date": r["date"], "doc": r["doc"]}
                i.by_order = True
            elif not i.ident.get("doc"):
                i.ident["doc"] = r["doc"]

    # ---- 3. after the batch: what really left the drafts list
    def verify(self):
        """Wait for Raintree to refresh the list (about 10 seconds after the last note on the recording), then read
        it again. A ticked note that is no longer there was signed; one that is still there wasn't."""
        self.step("Co-Sign: checking the drafts list")
        before = {(r["last"].lower(), r["date"]) for r in self.snapshot}
        settled, end = None, self.now() + 40
        refreshed_tab = False
        while self.now() < end:
            scr = self.look()
            if scr["state"] in ("popup", "pin"):
                if scr["state"] == "popup":
                    self.answer_popup(scr)
                else:
                    self.wait(1.0)
                continue
            if scr["state"] != "dashboard" or scr["busy"]:
                self.wait(1.0)
                continue
            seen = {(r["last"].lower(), r["date"]) for r in draft_rows(scr["words"])}
            count = sign_tab_count(scr["words"])
            changed = (count is not None and self.counts_before.get("sign") is not None and count != self.counts_before["sign"]) \
                or bool(before and seen and not before <= seen)
            if changed:
                break
            settled = settled or self.now()
            if self.now() - settled > 15 and not refreshed_tab and hasattr(self.io, "click_sign_tab"):
                refreshed_tab = self.io.click_sign_tab(scr["words"])   # Raintree's own Sign tab reloads the list
                settled = self.now()
                continue
            if self.now() - settled > 15:
                break
            self.wait(1.5)
        rows = self.read_whole_list()
        if not rows:
            raise Abort("couldn't read the drafts list")
        scr = self.look()
        self.counts_after = {"sign": sign_tab_count(scr["words"]), "open_tasks": open_tasks_count(scr["words"])}
        left = {(r["last"].lower(), r["date"]) for r in rows}
        self.still_in_drafts = [r for r in self.snapshot if (r["last"].lower(), r["date"]) in left]
        self.left_drafts = [r for r in self.snapshot if (r["last"].lower(), r["date"]) not in left]
        explained = set()
        for it in self.items:
            last, date = ((it.ident or {}).get("last") or "").lower(), (it.ident or {}).get("date")
            if not (last and date):
                continue
            if (last, date) in left:
                explained.add((last, date))
                if it.result in ("cosigned", "check"):
                    it.result, it.why = "notsigned", ("Still in the drafts list after the batch. " + (it.why or "")).strip()
            elif it.result == "check" and it.why.startswith("Save and Sign Off was clicked"):
                it.result, it.why = "cosigned", ""
        unexplained = [r for r in self.still_in_drafts if (r["last"].lower(), r["date"]) not in explained]
        loose_not = [i for i in self.items if not (i.ident or {}).get("last") and i.result == "notsigned"]
        if len(unexplained) > len(loose_not):   # a note left in drafts that Autopilot thought was signed, without knowing which one it was
            for it in self.items:
                if not (it.ident or {}).get("last") and it.result == "cosigned":
                    it.result = "check"
                    it.why = ("Couldn't read which patient this note was, and %d ticked note(s) are still in drafts: "
                              "see the list below." % len(unexplained))
        self.verified = True

    # ---- 4. one report, at the end
    def label(self, i):
        idn = i.ident or {}
        bits = [short_label(idn.get("first"), idn.get("last")) if idn.get("last") else f"Note {i.n}",
                idn.get("date") or "", idn.get("doc") or ""]
        return " ".join(x for x in bits if x)

    @staticmethod
    def row_label(r):
        return " ".join(x for x in (short_label(r["first"], r["last"]), r["date"], r["doc"] or "") if x)

    def report(self, started):
        mins = max(0, self.now() - started) / 60.0
        shown = [i for i in self.items if not getattr(i, "hidden", False)]   # update 68: one line per note
        done = [i for i in shown if i.result == "cosigned"]
        nots = [i for i in shown if i.result == "notsigned"]
        chk = [i for i in shown if i.result == "check"]
        earlier = [r for r in getattr(self, "earlier_rows", []) if not r.get("hidden")]
        self._reported = True
        if self.stopped and not self.user_stopped:
            self.snap("cosign stopped")
        try:
            STATE_FILE.unlink()        # the batch is over: the next one starts clean
        except Exception:
            pass
        b, a = self.counts_before.get("sign"), self.counts_after.get("sign")
        if self.verified:
            head = (f"Co-Sign: {len(self.left_drafts)} of {len(self.snapshot)} ticked note(s) left the drafts list "
                    f"(co-signed), {len(self.still_in_drafts)} still in drafts.")
        else:
            e_done = sum(1 for r in earlier if r.get("result") == "cosigned")
            e_nots = sum(1 for r in earlier if r.get("result") == "notsigned")
            e_chk = sum(1 for r in earlier if r.get("result") == "check")
            head = (f"Co-Sign: {len(done) + e_done} co-signed, {len(nots) + e_nots} not signed, "
                    f"{len(chk) + e_chk} to check.")
            done, nots, chk = done + [None] * e_done, nots + [None] * e_nots, chk + [None] * e_chk
        if self.stopped:
            head += f" Stopped: {self.stopped}"
        lines = [head]
        if self.took_over:
            lines.append("Took over a batch that was already under way, so there was no ticked list to check against.")
        if self.total:
            lines.append(f"Raintree's batch had {self.total} note(s); Autopilot handled {len(self.items)}.")
        if b is not None:
            lines.append(f"Sign tab count: {b} before" + (f", {a} after." if a is not None else "."))
        if self.items and not self.verified and not self.user_stopped and self.cfg.get("verify", True):
            lines.append("The drafts list couldn't be checked at the end, so look at it before relying on this.")
        lines.append(f"Time: {mins:.1f} minutes.")
        if earlier:
            word = {"cosigned": "co-signed", "notsigned": "NOT signed", "check": "check"}
            r_n = getattr(self, "restarts_so_far", 0)
            lines += ["", f"Before Co-Sign restarted itself ({r_n} time(s)):"]
            for k, r in enumerate(earlier, 1):
                lines.append(f"  {k}. {r.get('label', '?')}: {word.get(r.get('result'), r.get('result'))}"
                             + (f". {r['why']}" if r.get("why") else ""))
        for title, group in (("Note by note" if not earlier else "After the last restart", self.items),):
            if group:
                lines += ["", f"{title}:"]
                word = {"cosigned": "co-signed", "notsigned": "NOT signed", "check": "check"}
                for i in group:
                    lines.append(f"  {i.n}. {self.label(i)}: {word.get(i.result, i.result)}" + (f". {i.why}" if i.why else ""))
        if self.verified:
            if self.left_drafts:
                lines += ["", "Left the drafts list (signed):"] + [f"  {self.row_label(r)}" for r in self.left_drafts]
            if self.still_in_drafts:
                lines += ["", "Still in drafts (sign these yourself):"] + [f"  {self.row_label(r)}" for r in self.still_in_drafts]
        text = "\n".join(lines)
        for row in self.result_rows():
            self.emit(dict(row, t="cosign_item"))
        masked = self.masked(text)
        for r in earlier:   # names from the parts before a restart: their masked form in the saved copy
            if r.get("label") and r.get("label_masked"):
                masked = masked.replace(r["label"], r["label_masked"])
        self.emit({"t": "cosign_done", "summary": text, "summary_masked": masked,
                   "cosigned": len(self.left_drafts) if self.verified else len(done),
                   "notsigned": len(self.still_in_drafts) if self.verified else len(nots), "check": len(chk),
                   "stopped": self.stopped or ""})
        self.log(lines[0] if self.emit_is_ui() else text)
        return {"items": self.items, "summary": text, "stopped": self.stopped, "rows": self.result_rows()}

    def result_rows(self):
        """One row per note for the Results tab. After the end check, the ticked rows themselves are the truth
        (with Raintree's reason from the note when it can be matched); otherwise what was seen note by note."""
        if not self.verified:
            return [{"label": self.label(i), "result": i.result, "why": i.why} for i in self.items
                    if not getattr(i, "hidden", False)]
        by_key = {(((i.ident or {}).get("last") or "").lower(), (i.ident or {}).get("date")): i for i in self.items}
        # notes whose name couldn't be read (they opened scrolled down) are matched to the ticked rows still in
        # drafts in order, but only when the numbers agree, because Raintree works down the ticked list in order
        loose_rows = [r for r in self.still_in_drafts if (r["last"].lower(), r["date"]) not in by_key]
        loose_items = [i for i in self.items if not (i.ident or {}).get("last") and i.result == "notsigned"]
        if loose_rows and len(loose_rows) == len(loose_items):
            for r, i in zip(loose_rows, loose_items):
                by_key[(r["last"].lower(), r["date"])] = i
        out = []
        for r in self.left_drafts:
            i = by_key.get((r["last"].lower(), r["date"]))
            out.append({"label": self.row_label(r), "result": "cosigned",
                        "why": (i.why if i is not None and i.result == "check" else "")})
        for r in self.still_in_drafts:
            i = by_key.get((r["last"].lower(), r["date"]))
            why = i.why if i is not None and i.why else "Still in drafts after the batch."
            res = "check" if i is not None and getattr(i, "review", False) else "notsigned"
            out.append({"label": self.row_label(r), "result": res, "why": why})
        snap = {(r["last"].lower(), r["date"]) for r in self.snapshot}
        for i in self.items:   # notes opened that weren't in the ticked list as read before the batch
            k = (((i.ident or {}).get("last") or "").lower(), (i.ident or {}).get("date"))
            if k[0] and k not in snap and not getattr(i, "hidden", False):
                out.append({"label": self.label(i), "result": i.result, "why": i.why})
        return out

    def emit_is_ui(self):
        return getattr(self, "_ui", False)


# ---------------------------------------------------------------- the real Raintree, through Autopilot's Engine

class EngineIO:
    """Reads and touches Raintree through autopilot.Engine (its OCR, window and safety checks)."""

    def __init__(self, eng, ap):
        self.eng, self.ap = eng, ap

    def now(self):
        return time.monotonic()

    def sleep(self, s):
        time.sleep(s)

    def failsafe(self):
        t = time.monotonic()
        if getattr(self, "watch_only", False):
            self.ap.WATCH.beat()
            return 0.0
        try:
            self.eng.failsafe()                 # Stop, pause (waits here until Resume), Esc, top-left corner
        except (self.ap.Abort, self.ap.Stuck) as e:
            raise Abort(str(e))
        self.ap.WATCH.beat()
        spent = time.monotonic() - t
        return spent if spent > 1.0 else 0.0

    def active_region(self):
        """The Raintree window to read: the main one, unless another big Raintree window is in front (with
        several monitors Raintree can open its sign-off sheet as a second window). Edition 64.1."""
        region = self.eng.window_region()
        try:
            import ctypes
            from ctypes import wintypes
            main, pid = self.eng.rt_main()
            fg = self.ap.foreground_handle()
            if fg and pid and fg != main and self.ap.window_pid(fg) == pid:
                r = wintypes.RECT()
                ctypes.windll.user32.GetWindowRect(fg, ctypes.byref(r))
                w, h = r.right - r.left, r.bottom - r.top
                if w * h >= 0.6 * region[2] * region[3]:     # a full-size Raintree window, not a message
                    if getattr(self, "_other_window", None) != fg:
                        self._other_window = fg
                        self.note_other = True
                    return (r.left, r.top, w, h)
        except Exception:
            pass
        return region

    def quick_text(self, h):
        """A window's text and its children's, straight from Windows with a time limit (a window in the middle of
        closing can't make this hang). Edition 64.1."""
        import ctypes
        from ctypes import wintypes
        u = ctypes.windll.user32
        out = []
        budget = time.monotonic() + 0.3

        def text_of(hw):
            buf = ctypes.create_unicode_buffer(512)
            res = ctypes.c_size_t(0)
            if u.SendMessageTimeoutW(hw, 0x000D, 512, buf, 0x0002, 100, ctypes.byref(res)):   # WM_GETTEXT
                t = buf.value.replace("&", "").strip()
                if t:
                    out.append(t)
        try:
            text_of(h)
            proc = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

            def cb(hw, _):
                if time.monotonic() > budget:
                    return False
                if u.IsWindowVisible(hw):
                    text_of(hw)
                return True
            u.EnumChildWindows(h, proc(cb), 0)
        except Exception:
            pass
        return " ".join(out)

    def look(self):
        ap, eng = self.ap, self.eng
        region = self.active_region()
        img = ap.grab(region)
        words = words_from_image(img, region, eng.recipe, ap)
        try:   # never Autopilot's own words (update 50)
            words = ap.drop_covered_words(words, ap.autopilot_cover_rects())
        except Exception:
            pass
        pops = []
        try:
            for h, cls, rect in eng.window_popups():
                if re.search(HINT_CLASS_RX, cls or "", re.I):
                    continue                    # a tooltip window: never a pop-up (edition 64.1)
                try:
                    txt = self.quick_text(h)
                except Exception:
                    txt = ""
                pops.append({"hwnd": h, "rect": rect, "text": txt, "cls": cls})
        except Exception:
            pass
        try:
            boxes = self.pin_boxes()
        except Exception:
            boxes = []
        return {"words": words, "region": region, "popups": pops, "img": img, "img_origin": region[:2],
                "fg_ok": self.raintree_in_front(), "pin_boxes": boxes}

    def describe(self, words):
        return self.eng.landmarks(words)

    def private(self, *names):
        self.ap.private_name(*names)

    def screenshot(self, label):
        try:
            return self.eng.save_failure_shot(label)
        except Exception:
            return None

    def pin_boxes(self):
        """Visible password boxes in Raintree's windows, found through Windows itself:
        [{'hwnd', 'rect': (l, t, r, b)}], top to bottom. Never reads what is in them."""
        import ctypes
        from ctypes import wintypes
        u = ctypes.windll.user32
        main, pid = self.eng.rt_main()
        if not pid:
            return []
        tops = sorted((h for h, _c, _r in self.ap.process_windows(pid)), key=lambda h: h == main)  # pop-ups first
        found = []
        budget = [time.monotonic() + 0.4]
        proc = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

        def cb(h, _):
            try:
                if not u.IsWindowVisible(h):
                    return True
                buf = ctypes.create_unicode_buffer(128)
                u.GetClassNameW(h, buf, 128)
                if "edit" not in buf.value.lower():
                    return True
                style = u.GetWindowLongW(h, -16)
                pw = bool(style & 0x20)   # ES_PASSWORD
                if not pw and time.monotonic() < budget[0]:   # asking each box costs a little: 0.4 s at most
                    res = ctypes.c_size_t(0)
                    if u.SendMessageTimeoutW(h, 0x00D2, 0, 0, 0x0002, 100, ctypes.byref(res)):  # EM_GETPASSWORDCHAR
                        pw = res.value != 0
                if pw:
                    r = wintypes.RECT()
                    u.GetWindowRect(h, ctypes.byref(r))
                    if r.right - r.left > 10 and r.bottom - r.top > 6:
                        found.append({"hwnd": int(h), "rect": (r.left, r.top, r.right, r.bottom),
                                      "top": int(u.GetAncestor(h, 2) or 0)})   # GA_ROOT: the PIN box's window
            except Exception:
                pass
            return True

        cbp = proc(cb)
        for top in tops:
            try:
                u.EnumChildWindows(top, cbp, 0)
            except Exception:
                pass
        return sorted(found, key=lambda b: b["rect"][1])

    def find_button(self, rx):
        """A button in Raintree's windows whose label matches rx, found through Windows itself (its label is
        read from the button, not from the screen picture). Returns {'cx','cy','rect','text'} or None."""
        import ctypes
        from ctypes import wintypes
        u = ctypes.windll.user32
        main, pid = self.eng.rt_main()
        if not pid:
            return None
        found = []
        budget = [time.monotonic() + 0.6]
        proc = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

        def cb(h, _):
            try:
                if time.monotonic() > budget[0] or not u.IsWindowVisible(h):
                    return True
                buf = ctypes.create_unicode_buffer(128)
                u.GetClassNameW(h, buf, 128)
                if "button" not in buf.value.lower() and "btn" not in buf.value.lower():
                    return True
                text = ctypes.create_unicode_buffer(256)
                res = ctypes.c_size_t(0)
                if not u.SendMessageTimeoutW(h, 0x000D, 256, text, 0x0002, 150, ctypes.byref(res)):  # WM_GETTEXT
                    return True
                label = text.value.replace("&", "").strip()
                if label and re.search(rx, label, re.I):
                    r = wintypes.RECT()
                    u.GetWindowRect(h, ctypes.byref(r))
                    if r.right - r.left > 8 and r.bottom - r.top > 8:
                        found.append({"text": label, "rect": (r.left, r.top, r.right, r.bottom),
                                      "cx": (r.left + r.right) / 2, "cy": (r.top + r.bottom) / 2})
            except Exception:
                pass
            return True

        cbp = proc(cb)
        for top in [main] + [h for h, _c, _r in self.ap.process_windows(pid) if h != main]:
            try:
                u.EnumChildWindows(top, cbp, 0)
            except Exception:
                pass
        return max(found, key=lambda b: b["cy"]) if found else None

    def field_length(self, hwnd):
        """How many characters a box holds (Windows tells the count even for a password box; never the text)."""
        try:
            import ctypes
            res = ctypes.c_size_t(0)
            if ctypes.windll.user32.SendMessageTimeoutW(hwnd, 0x000E, 0, 0, 0x0002, 300, ctypes.byref(res)):  # WM_GETTEXTLENGTH
                return int(res.value)
        except Exception:
            pass
        return None

    def raintree_in_front(self):
        main, pid = self.eng.rt_main()
        fg = self.ap.foreground_handle()
        return bool(fg and pid and self.ap.window_pid(fg) == pid)

    def focus_main(self):
        if self.raintree_in_front():
            return True
        try:
            self.eng.win.set_focus()
            time.sleep(0.3)
        except Exception:
            pass
        return self.raintree_in_front()

    def focus_window(self, hwnd):
        """Bring one pop-up to the front. True only if that pop-up (or another new Raintree pop-up) is now in
        front, so Enter can never land in the note or the dashboard behind it."""
        try:
            from pywinauto import Desktop
            Desktop(backend="win32").window(handle=hwnd).set_focus()
            time.sleep(0.3)
        except Exception:
            pass
        fg = self.ap.foreground_handle()
        if not fg:
            return False
        if fg == hwnd:
            return True
        main, pid = self.eng.rt_main()
        base = getattr(self.eng, "rt_baseline", set()) or set()
        return bool(pid and self.ap.window_pid(fg) == pid and fg != main and fg not in base)

    def click(self, x, y):
        self.eng.pg.click(int(x), int(y))
        self.park()

    def park(self):
        """Move the mouse to an empty spot (Raintree's title bar) so no tooltip opens over a button."""
        try:
            l, t, w, h = self.eng.window_region()
            self.eng.pg.moveTo(int(l + w * 0.35), int(t + 10))
        except Exception:
            pass

    def wheel(self, x, y, notches):
        self.eng.wheel(x, y, notches)

    def click_sign_tab(self, words):
        """Click Raintree's own '(nn) Sign ...' tab to reload the drafts list (never a Sign button)."""
        tab = self.eng.sign_off_tab(words)
        if not tab:
            return False
        self.eng.pg.click(int(tab["cx"]), int(tab["cy"]))
        time.sleep(2.0)
        return True

    def key(self, name):
        from pywinauto.keyboard import send_keys
        send_keys({"enter": "{ENTER}", "esc": "{ESC}", "select_all": "^a", "f10": "{F10}", "alt_s": "%s"}[name])

    def type_text(self, text, gap=0.0):
        """Type letters and digits, one key at a time with a pause between them when gap is set."""
        from pywinauto.keyboard import send_keys
        chars = [c for c in str(text) if c.isalnum()]
        if not gap:
            send_keys("".join(chars))
            return
        for c in chars:
            send_keys(c)
            time.sleep(gap)


def words_from_image(img, region, recipe, ap):
    """The same word boxes as Engine.screen_words(), from a screenshot already taken (so the ticks are read
    from exactly the picture the words came from)."""
    big = max(img.width, img.height)
    scale = max(1.0, min(2.0, 3900 / big))
    if scale < 1.1:
        scale = 1.0
    src = img.resize((int(img.width * scale), int(img.height * scale))) if scale != 1.0 else img
    data = ap.read_screen_words(src, recipe)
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
    return words


def run_cosign(eng, ap, mode, ask, log, emit=None):
    """Connect to Raintree and run one co-sign batch. Returns the result dict."""
    cfg = dict(DEFAULTS, **(eng.recipe.get("settings", {}).get("cosign", {}) or {}))
    eng.connect()
    time.sleep(0.5)
    eng.remember_normal_windows()   # Raintree's windows now: anything new later is a pop-up
    # ...except a pop-up or PIN box that is already up (taking over mid-batch): that one still needs answering
    try:
        main, pid = eng.rt_main()
        fg = ap.foreground_handle()
        for h, _cls, _rect in eng.rt_windows():
            txt = ""
            try:
                txt = eng.popup_text(h) or ""
            except Exception:
                pass
            if h == fg or re.search(PIN_RX + "|" + TITLE_RX + r"|\bOK\b|\bYes\b", txt, re.I | re.M):
                eng.rt_baseline.discard(h)
    except Exception:
        pass
    cs = CoSign(EngineIO(eng, ap), cfg, mode, ask, log, emit)
    cs._ui = emit is not None
    try:
        return cs.run()
    except Restart:
        # no report on purpose: the window sees Co-Sign end without one and starts it again (edition 64.1)
        try:
            sys.stdout.flush()
        except Exception:
            pass
        import os
        os._exit(4)



def run_watch(minutes=None):
    """'Co-Sign Watch Only.bat': records what Co-Sign sees while you sign by hand, and saves the record in the
    History tab's logbook (names as initials). Presses nothing."""
    import json
    import autopilot as ap
    recipe = ap.load_recipe(str(HERE / "recipe.visit-start-by-name.json"))
    cfg = dict(DEFAULTS, **(recipe.get("settings", {}).get("cosign", {}) or {}))
    if minutes:
        cfg["watch_minutes"] = minutes
    eng = ap.Engine(recipe, {"sections": {}, "interventions": [], "post_charges": False}, "run", None)
    eng.connect()
    eng.remember_normal_windows()
    lines = []

    def emit(o):
        if o.get("t") == "detail":
            lines.append(o["m"])
            print(o["m"], flush=True)

    print(f"Co-Sign watch only (edition {COSIGN_EDITION}). Sign your notes in Raintree as usual; this presses nothing.")
    print(f"It stops by itself after {cfg['watch_minutes']} minutes, or press Ctrl+C here.\n", flush=True)
    io = EngineIO(eng, ap)
    io.watch_only = True
    cs = CoSign(io, cfg, "watch", lambda p: "n", log=lambda m: None, emit=emit)
    started = cs.now()
    try:
        res = cs.watch(started)
        summary = res["summary"]
    except KeyboardInterrupt:
        summary = f"Co-Sign watch only: ended with Ctrl+C after {(cs.now() - started) / 60:.1f} minutes."
    rec = {"time": time.strftime("%H:%M:%S"), "kind": "cosign", "who": "", "result": "Watch", "summary": summary,
           "lines": [cs.masked(x) for x in lines], "version": f"{COSIGN_VERSION} (Co-Sign {COSIGN_EDITION})"}
    try:
        (HERE / "logbook").mkdir(exist_ok=True)
        with open(HERE / "logbook" / f"{time.strftime('%Y-%m-%d')}.jsonl", "a", encoding="utf-8") as fh:
            fh.write(json.dumps(rec) + "\n")
        print("\nSaved in the History tab (choose 'Everything'). Press Report a problem there to send it.")
    except Exception as e:
        print(f"\nCouldn't save the record ({e}).")


if __name__ == "__main__":
    if "--watch" in sys.argv:
        run_watch()

# Raintree Autopilot

Fills a visit note in the Raintree desktop app for you: it clicks tabs, checks
intervention boxes, enters minutes and units, and types each SOAP section into
its field. It stops before signing. You review and sign the note yourself.

The one exception is **Co-Sign** (update 48), which you choose on purpose: it signs off the notes you
ticked yourself in Raintree's Draft Clinical Documents list. See "Co-Sign" below.

## What changed in update 70: two more ways to the Assessment tab

Assessment has no keyboard shortcut (no Alt letter, and Ctrl+Tab doesn't move between tabs), so it is the one
tab Autopilot has to find on screen. If its label can't be read, Autopilot now tries, in order:
- **Windows accessibility**: if Raintree tells Windows where the tab is, Autopilot clicks there.
- **Its learned place**: each time Assessment is read normally, Autopilot notes where it sits next to the other
  tabs (Activities, Goals, ...) in `tab_spots.json` (positions only, no patient data). When the label can't be
  read, it clicks that spot next to whichever neighbour it can read. It works at any display scaling and with
  Raintree's left menu open or closed.
As before, the click only counts once the Assessment page itself shows.

## What changed in update 70

- **Assessment tab, two more ways in** (it has no Alt letter and Ctrl+Tab doesn't move tabs): through Windows
  accessibility if Raintree shows its tabs there, and otherwise at the place Autopilot learned it sits next to
  Activities (or another tab) the last time it read it. The place is kept in `tab_spots.json` (no patient data).
- **Co-Sign unticks known problem notes before the batch.** A note Raintree sent back in an earlier batch is
  unticked before Sign Off Selected is pressed and listed as "Check: Saved for review". Co-Sign tells you when it
  does this. A note drops off that list once it's signed by hand, or after 14 days. Only salted codes are kept
  (`cosign_bounced.json`), never names.

## What changed in update 69: click + ` to queue

- **Click a patient's name (or their note's row) in Raintree, then press ` ** (the key under Esc, left of 1) to
  add that patient to the queue, just like a middle-click. The ` uses your last click in Raintree (if it was
  within 20 seconds), otherwise wherever the pointer is.
- The ` never reaches Raintree, so no stray ` lands in a comment box. Shift+` (~), Ctrl/Alt+` and every other
  program are left alone. Pressing ` doesn't count as touching the keyboard during a run.
- Turn it off with `"cue": {"backtick": false}` in your settings.

## What changed in update 68 (your rules)

- **Every alert: Enter 5 times, then Esc 2 times** (Autopilot and Co-Sign, on the dashboard, while a note opens,
  and in pop-up windows). If it is still there, that round once more, then it stops and asks you to close it.
- **Co-Sign: a note that comes up a 2nd time in one batch is not tried again.** Its Save and Sign Off didn't sign
  it, so it gets Esc, shows once in Results as "Check: Saved for review", and is unticked on the dashboard before
  Sign Off Selected is pressed again, so Raintree stops bringing it back.

## What changed in update 67

- **Raintree's left menu left open over a note.** On 12-08 every note opened with the Main menu (Dashboard,
  Schedule, Patient ...) still open. That pushes the note right and down and cuts it off, so Foto, Reason and
  the comments could not be reached, and each note sat for minutes until you clicked into it. Autopilot now
  sees the open menu and clicks the note's title to close it, as your click did.
- **The patient "Alert For ... Clinical Concern" window over the dashboard** stopped the queue ("Could not get
  back to the dashboard"). It now gets Enter until it closes (Continue every third time), per your rule.
- **Co-Sign: a note that keeps coming back.** Two notes went round 15 times on 12-08, each counted as co-signed.
  A note that opens again in the same batch is now marked NOT signed; after one more try it gets Esc, and if
  Raintree keeps going round the same notes Co-Sign stops and says so.

## What changed in update 66: Enter until Raintree comes back (your rule)

- **Co-Sign, a screen it doesn't recognise:** Enter, again and again (every 4 seconds), until Raintree is back on
  the dashboard or the next note. F10 is no longer pressed there. Each Enter that brings up a new screen counts as
  progress, so a long run of alerts never trips the one-minute limit; only the same screen sitting still does.
- **Co-Sign, after Save and Sign Off:** Enter up to 8 times before F10, and Esc only as the very last resort.
- **Co-Sign, a note with no Save and Sign Off showing:** after the 8-second wait, Enter twice (an alert may be
  hiding the button) before F10.
- **Co-Sign pop-ups:** Enter up to 8 times on the same one (was 4); up to 40 pop-ups in a row (was 14).
- **Opening a note:** Enter up to 15 times while it opens (was 5); up to 20 late pop-ups (was 4); pop-ups get
  Enter, with every third press clicking OK instead. Esc is no longer pressed on them.

## What changed in update 65

- **Assessment tab (notes):** Autopilot now groups the row of tabs by height on screen. Windows' text reader
  often hands back a wide row of tabs in pieces (more so at 125% scaling), and the old check looked at only
  one piece, so it turned down the real Assessment tab ("Could not find the Assessment tab").
- **A long Done = Yes check is no longer called "stuck"** while it is still scrolling the list.
- **Co-Sign waits up to 8 seconds for Save and Sign Off** before treating a note as the standard view.
  Raintree draws the tabs before the button bar; F10 in that moment saved the note unsigned.
- **Birth dates are no longer read as the note date** (e.g. 07-26-02).
- **Co-Sign's own notes are no longer reported as "Raintree said".**

## Co-Sign edition 64.1 (Co-Sign only: note runs and the window are exactly update 64)

The window still says **update 64**; Co-Sign's own record starts with "pre-flight: edition 64.1".

1. **Tooltips are not pop-ups.** The little "Shortcut: Alt+S" hint over a button is never answered with Enter (Enter
   there could press the button under it a second time).
2. **The mouse is parked** on Raintree's title bar after every click, so tooltips don't appear.
3. **Save and Sign Off by Alt+S** (its own shortcut). Only if the key can't go to Raintree is the button clicked.
   Alt+S is used only when Save and Sign Off is on screen (in a note's standard view Alt+S means Subjective).
4. **Pop-up text is read with a time limit**, so a window that is closing can't make Co-Sign hang.
5. **Raintree's batch counter ("2 of 8") is the main progress signal**: if it hasn't moved for a minute, Co-Sign restarts.
6. **One recovery order** for a screen that isn't moving on, each key once, 4 seconds apart: a note after Save and
   Sign Off: Enter, F10, Esc; a note in the standard view (after its F10s and scrolling): Enter, Esc; an unrecognised
   screen: Enter, F10, Enter; "Please wait": Enter after 20 seconds. Still stuck a minute after it started: Co-Sign
   restarts itself (the window starts it again, it takes over). After 5 restarts it stops, with a screenshot.
7. **One report across restarts**: the results so far are saved (cosign_state.json) and the restarted Co-Sign's report
   covers the whole batch ("Before Co-Sign restarted itself").
8. **Screenshots** at every stall, restart and stop (failure_shots, kept 3 days, at most 12 per batch).
9. **Several Raintree windows**: Co-Sign reads whichever big Raintree window is in front.
10. **Pre-flight check** before anything is pressed: Co-Sign and Autopilot from the same update, PIN set, Raintree found,
    and a note if the Autopilot bar is over Raintree or Raintree has several big windows.
11. **Co-Sign Watch Only.bat**: you sign a few notes by hand; Co-Sign presses nothing and records every screen and what it
    would have pressed (with screenshots). The record goes into the History tab. Close the Autopilot bar first.

## What changed in update 64: nothing waits more than a minute (Co-Sign)

Your records showed Co-Sign going silent right after clicking Save and Sign Off, for 9, 20 and 10 minutes, until you
pressed Stop. Now, whatever the cause:

- **Every Co-Sign wait is 60 seconds at most**, whatever a setting says ("Please wait" gets Enter after 20 seconds).
- **If nothing is recorded for a minute**, Co-Sign drops whatever it was doing, writes down where it was, and looks at
  the screen again (so the Enter / F10 rule applies).
- **If Co-Sign freezes so hard that nothing in it can run**, the freeze recorder writes where it froze
  (`hang_report.txt`) and ends it after 60 seconds, and the window **starts Co-Sign again**, which takes over from
  whatever Raintree is showing (up to 5 times per batch; never after you press Stop). The window does the same if
  Co-Sign gives no sign of life for 75 seconds.
- **A pause** (from touching the mouse or keyboard) now carries on by itself after a minute without touching, and it
  is written in the Co-Sign record.

## What changed in update 63: Co-Sign waits out a busy Raintree

**"An event was unable to invoke any of the subscribers"** is Windows' accessibility layer failing because Raintree
was too busy to answer (it happened right after Save and Sign Off on an Evaluation). Co-Sign took that one failure
as the end of the batch. Now: Raintree's window is found straight from Windows (which never waits on Raintree), a
failed screen reading is retried every 2 seconds for up to a minute, and a failed moment anywhere in the batch is
recorded and waited out; only failures that keep coming for over a minute stop it.

**"Not moving" is judged more sensibly.** Two readings of the same page differ a little, and before, a busy page kept
looking "changed", so the Enter/F10 rule never fired. Now a page counts as the same if it is mostly the same and it
is the same note (same patient and date), so the rule fires on a stuck page but never on the next note.

**A note counts as signed when Raintree opens the next note after Save and Sign Off,** even if the "Please wait" in
between couldn't be read.

## What changed in update 62: Scaling choice

**No more "best at 100%" warning.** 100% isn't needed: Autopilot measures in real screen pixels and reads text whatever
its size (your laptop runs at 150%). The new **Scaling** choice on the panel (next to Rewording) says which scaling you
use: **Auto** (measures the monitor Raintree is actually on, which matters with several monitors), **100%**, **125%**
or **150%**. Autopilot only warns when Raintree's screen isn't at the scaling you chose. The diagnostic shows Raintree's
screen scaling and your choice. (Settings > display_scaling.) The choice doesn't change how clicking or reading works:
both already adjust to the screen by themselves.

## What changed in update 61

**Co-Sign finds Sign Off Selected even when the text reader can't read it.** The button's label is now recognised
when it is read slightly wrong ("Sign 0ff Selected", "SignOff Selected"), and when it isn't read at all (as happens
on coloured buttons) Co-Sign asks Windows for the button by its label instead, the same way it finds the PIN box.
If it still can't be found, Co-Sign says so, records which of Raintree's words it saw, and saves a screenshot
(failure_shots, kept 3 days). You can always press it by hand and then the plane: Co-Sign takes over.

## What changed in update 60

**Fixes the crash at start-up** ("_wrap() takes from 1 to 2 positional arguments"). Update 50 accidentally removed one
line of code, so every result added to the Results tab (after each patient and each Co-Sign) raised an error. Up to
update 55 that error stopped the window from listening at all (the hangs and "won't reset" you saw), and from update
54 on it also crashed Autopilot at start-up as soon as the History tab had a record.

**Desktop shortcut.** `Make Desktop Shortcut.bat` makes the "Raintree Autopilot" icon on your desktop and in the Start
menu. Autopilot also keeps them right by itself at start-up, now that its icon file (`Raintree_Autopilot.ico`) is in
the ZIP; it was missing before, which is why no shortcut appeared.

**Mixed files warning.** If Windows "skips" files while extracting an update, only the new files arrive and the old ones
stay. Autopilot now checks at start-up that its main files are from the same update and tells you if they aren't.
When extracting, always choose **Replace the files in the destination**.

## What changed in update 59: F10 = Save in Co-Sign

**A note that opens in the standard view** (its tabs showing, no Save and Sign Off) gets **F10** (Save), as you do it:
up to 2 presses, 4 seconds apart. Only if that doesn't move it on does Co-Sign scroll to look for Save and Sign Off.
(Settings > cosign: f10_presses, f10_wait_seconds.)

**A stuck note** (after Save and Sign Off, or in the standard view) gets Enter, Enter, then F10, F10 as the second
pass, then a last Enter; Esc stays the very last resort. (Settings > cosign: stuck_note_keys.) Pop-ups and the
dashboard never get F10.

**In the report,** a note that was only saved with F10 (Save and Sign Off was never clicked on it) is listed as
**check**, not co-signed: saving it is not proof it was signed, so look at those few by hand.

## What changed in update 58: Co-Sign back on the dashboard

**The dashboard is recognised even when part of it is cut off.** Update 57 only knew the dashboard by its "Draft
Clinical Documents" heading; with that out of view it took the dashboard for a note and stopped with "Save and Sign
Off isn't on screen". Now it also knows it by "Dashboard for", the Cosign List, the Sign Off Selected button and its
tab row (RTConnect, Provider Visits, Visit Summary, Service Tickets, Case Load).

**Back on the dashboard with notes still ticked:** Co-Sign presses **Sign Off Selected** again and carries on (no
question: the batch was already confirmed or started by you). If the button is cut off at the bottom of the screen, it
scrolls the page down to find it. It does this at most 5 times in a batch, and only while the number of ticked notes
keeps going down, so it can never loop. With nothing ticked any more, the batch is simply over.

## What changed in update 57

**If Autopilot can't start, it now says why.** Started from the .bat file there is no window for error messages, so a
crash while starting simply looked like "nothing happens". Now a message box shows the error and it is saved in
`startup_error.txt` (send that file to Claude). Errors inside the running window are written to `window_errors.txt`.
A problem in the History tab can no longer stop Autopilot from opening.

**Start Autopilot (show errors).bat** starts Autopilot with a black window that stays open and shows any error.
Use it only if the normal start doesn't open Autopilot.

## What changed in update 56

**Co-Sign types the PIN the way you do.** It no longer clicks into the PIN box and no longer presses select-all there:
either one opens an extra box in the field, which is what kept the PIN from being accepted. Raintree already has the
cursor in the PIN box, so Co-Sign just types the digits one at a time (0.35 s apart, settings > cosign >
pin_key_gap), then Enter, then waits for Raintree to check it (update 55).

**Co-Sign can always be reset and started again.** The window handles Autopilot's messages in a loop that, in
updates up to 55, stopped for good if anything went wrong while handling one (for example while a run was ending):
the window then never noticed the run was over, the plane stayed greyed out, and only closing Autopilot helped.
Now the loop always carries on, a run that was ending is reset anyway, the problem is recorded in the History tab
("Window error"), and the bar also resets itself if it ever shows "running" with nothing actually running.

## What changed in update 55

**Co-Sign waits for Raintree to check the PIN.** Raintree takes a few seconds to check a PIN (about 4 seconds on your
record) and keeps the PIN box on screen meanwhile. Updates 51 to 54 looked again after 2 seconds, still saw the box,
took that as "not accepted" and typed the PIN again into a box Raintree was still checking, which spoiled it. Now it
waits for the PIN box to go away (up to 15 seconds, settings > cosign > pin_wait_seconds) before typing again, unless
Raintree shows a message first (such as "Invalid PIN"), which gets Enter.

**History tab past midnight.** It now moves on to the new day by itself, so runs after midnight aren't hidden under the
day Autopilot was opened. If a day has nothing to copy, it says why.

## What changed in update 54: History tab and "Report a problem"

**History tab** (next to Errors). Everything that happened, by day, for the last 7 days: each note that had a problem
(with its full step-by-step record), each Co-Sign batch, anything that got stuck, any freeze the freeze recorder caught,
and when Autopilot was started (with its update number) and stopped. Choose the day at the top left; **Problems**
shows only what went wrong, **Everything** shows the rest too. Double-click a row to read its whole record (with Copy
and Save). **Copy** puts the day's list on the clipboard to paste into the chat.

**Report a problem** makes one file, `reports/Autopilot-report-<date>_<time>.zip`, and opens the folder: attach it in
the chat. It holds the 7-day history, `hang_report.txt`, the end of `autopilot.log`, the last diagnostic report, the
log panel, your settings (with the PIN hidden) and the update/Windows version. It never holds screenshots (they show
patient information: attach those yourself if you want) or the PIN.

**Privacy.** A note that saved and exited properly is kept only as a count: no name, no details (as before). First
names are masked (D**** R), the step records use initials, `autopilot.log` now writes initials instead of patient names,
and the saved copy of a Co-Sign report uses initials too. Everything stays on this PC unless you send it.

## What changed in update 53

**Co-Sign: any screen that doesn't move on gets Enter** (your rule). If the same screen is still showing after
4 seconds, Autopilot presses Enter, and again every 4 seconds, up to 5 times on that screen. This covers pop-ups it
can't name, an unrecognised screen, and a note that stays put after Save and Sign Off (Enter comes before Esc there).
"Please wait" gets Enter only if nothing at all changes for 45 seconds. Never on the dashboard, never before Save and
Sign Off has been clicked on a note, and Save and Sign Off is still never clicked twice on the same note.
Pop-ups get up to 4 Enters before Esc is tried. (Settings > cosign: stall_seconds, stall_enters, busy_stall_seconds.)

**Co-Sign can always be started again.** After a batch ends or you press Stop, Co-Sign stays chosen on the bar
(before, the bar went back to 1: Note, so the plane ran the queue). Stop ends a Co-Sign within 6 seconds. And the
window can no longer get stuck thinking a run is still going: an unreadable character in Autopilot's messages used to
stop the window listening, and a question box left from a stopped run is now closed.

## What changed in update 52

**Fixes a problem from update 50 on screens with display scaling (125%, 150%).** The check that hides the Autopilot bar
from screen reading measured the bar in the wrong place at those settings, so it always failed, and the bar then
minimized itself while each patient ran. A minimized bar also hid Autopilot's questions (so Co-Sign never started:
its "Co-sign the ticked notes?" box was hidden) and the Resume button after a pause (so a pause looked like a hang).
Now the bar is measured in real screen pixels, and the bar is never minimized by this check: if Windows can't hide it,
Autopilot just ignores what is under the bar.

**Co-Sign and the PIN box.** The PIN box is now found through Windows itself (as a password box), so it is recognised
even when its "Enter PIN" title is misread (update 51 sometimes saw it as an unrecognised screen). Autopilot clicks into
the box, types the PIN, checks through Windows that the PIN actually arrived in the box (it only counts the
characters, never reads them), and only then presses Enter. A message over the PIN box such as "Invalid PIN" gets
Enter first. The Co-Sign result line now says why a batch stopped, and an unrecognised screen is recorded with
Raintree's button words on it and a screenshot (in failure_shots, kept 3 days).

## What changed in update 51: Co-Sign takes over at any point

Co-Sign no longer has to start from the dashboard. Press the plane with Co-Sign chosen at **any** moment of a batch
sign-off and it looks at the screen and does what that screen needs:

- **Dashboard with notes ticked:** asks you once, then clicks **Sign Off Selected** (as before).
- **Enter PIN / password box:** types the PIN, then Enter. A box worded "Password" is recognised too.
- **A note:** clicks **Save and Sign Off** once. If the button is out of view (a small screen, or the note opened
  scrolled), it scrolls the page to find it; if it still can't, it stops and says so instead of waiting silently.
- **Any pop-up:** Enter (Esc only if Enter doesn't close it). A pop-up already showing when you start is answered too.
- **Please wait:** waits.

When it takes over mid-batch it doesn't ask first (the batch is already under way) and it looks at a note twice before
clicking, so Save and Sign Off is never clicked twice. If it can't tell what Raintree is showing for 10 seconds, the bar
says so. Every screen it saw and every action it took go into a step-by-step record: cleared if every note signed
cleanly, otherwise shown in the log panel and saved in `failed_notes` (3 days).

## What changed in update 50

**Pop-ups: Enter first, always.** On every pop-up Autopilot presses Enter. Only if Enter doesn't close it does it click
the pop-up's OK, and Esc is the last resort (never on the dashboard). This includes the payor **Warning**
(Auth # / simple visit counting), even when it shows up several seconds late.

**A note that won't come up.** If Raintree seems stuck after the note is opened, Autopilot presses Enter to bring it
up: the first after 4 quiet seconds, then every 3 seconds, **up to 5 times**. If the note still isn't up a few seconds
after the 5th, it closes the note and starts the next patient in the queue. Enter is never pressed while a note is
already showing. (Recipe: `enter_retries`, `enter_after`, `enter_every`, `enter_final_wait` on the open step.)

**The panel stays off Raintree while a patient runs.** In update 49, the panel opened itself over Raintree when a
patient got stuck, and Autopilot then read its own status line ("Foto not required", "Reason: ...") as if it were
Raintree. Now: the panel shrinks to the bar while a patient runs and errors wait in the Errors tab until nothing is
running; the bar and banner are hidden from Autopilot's screen reading (you still see them); anything of
Autopilot's still on screen is ignored; a box under the bar is reported "check by hand", never "already checked";
a click that lands on the bar goes through to Raintree; and typing always goes to Raintree. If your Windows can't
hide the bar from screen reading, the bar minimizes while each patient runs instead. While a patient runs, your own
screenshots won't show the bar either.

**The log panel.** Every patient gets a step-by-step record (each step, how long it took, what was tried, which
pop-ups were closed and how, and a summary of what was on screen at a failure). For a note that **saved and exited
properly**, that patient's lines are **erased** from the log panel and from `autopilot.log`, and nothing is kept.
For any other result (Check, Skipped, Not found, stuck, stopped) the full record appears in the log panel and is saved
in the `failed_notes` folder, one file per day, first names masked, deleted after 3 days. The record never holds a
patient's full name (it uses initials) or any note text.

**If Autopilot ever freezes,** `hang_report.txt` records exactly where in Autopilot's own code it was (code locations
only, no patient information). Send it along with the screenshots. Time spent paused by the hands-off guard no longer
counts as "no response", and Autopilot no longer checks every open program when finding Raintree (it remembers
Raintree's program file the first time).

## Co-Sign: batch sign-off of the notes you ticked (update 48)

1. In Raintree, go to the dashboard's **(nn) Sign ...** tab and tick the notes to co-sign (the blue arrow
   in the first column), exactly as you do now.
2. On the Autopilot bar, click the workflow button (it reads **1: Note**) and choose **Co-Sign**. It now
   reads **✍ Co-Sign**.
3. Press the plane ✈. Autopilot reads the ticked notes and asks once: **Co-sign them** or **Cancel**.
   Nothing is clicked before you answer.
4. It clicks **Sign Off Selected**, types the PIN at **Enter PIN**, and for each note Raintree opens:
   - clicks **Save and Sign Off** once (never twice on the same note),
   - presses **Enter** on every pop-up after it (Alert / Clinical Concern, Prompt, messages), and **Esc**
     only if Enter didn't close one,
   - waits out **Batch review & signOff / Please wait** without pressing anything,
   - presses **Esc** on a note that won't sign (still open after Raintree's message, or nothing happens for
     25 seconds), so Raintree moves on to the next note. **Esc is never pressed on the dashboard.**
5. When the batch is over it waits for the drafts list to refresh (about 10 seconds), reads it again, and
   shows one report: which ticked notes left the drafts list (co-signed) and which are still there, with
   Raintree's reason when it gave one (for example "Posting validation failed, cannot sign off. No charges
   found for posting."). The same appears in the **Results** tab as **Co-signed** / **Not signed**.
6. The bar goes back to **1: Note** afterwards, so the next press of the plane runs your queue as usual.
   Co-Sign never runs patients from the queue.

The box beside Start still applies: **Run on its own** (one confirmation, then the whole batch), **Ask me before
each change** (asks before each note: Sign this one / Skip / Stop; Skip presses Esc on that note), and **Test only**
(reads the ticked notes and finds Sign Off Selected, and clicks nothing).

Stop, Esc and the hands-off pause work as usual. If you touch the mouse, it pauses where it is; press **Resume**
and it carries on with the same note. Time spent paused never counts toward the 25-second wait.

It stops and tells you (never loops) if: Raintree keeps asking for the PIN (3 tries), a pop-up won't close with
Enter twice and Esc twice, a note stays open after Esc twice, or "Please wait" lasts 4 minutes.

**The PIN** is in the recipe as `1111`. To change it, put this in `settings.local.json`:
`{ "settings": { "cosign": { "pin": "1234" } } }`. It is never written to the log. Anyone using your unlocked
laptop could run a batch with it, so lock the screen when you step away.

Notes that open scrolled down show no patient name. Raintree works down the ticked list in order, so those
notes are named from the list, and only when the order checks out. The list itself (what left drafts and what
didn't) is always the final word in the report.

## How it fits together

1. Write the note in the **note assistant** app, then click **Copy for Autopilot**.
2. Run Autopilot. It reads the note from your clipboard and fills Raintree.
3. Review the note in Raintree and sign it.

A **recipe** (`recipe.json`) tells Autopilot which controls to use on your
Raintree screens. You set it up once per note template.

## Updating

Extract each update ZIP into the same Autopilot folder and choose **Replace the files**.
You don't need to run Setup again. Python, the add-ons, Ollama and the rewording model stay
installed outside this folder, and your `queue.txt` is never overwritten. If you do run Setup
again, it notices Ollama and the model are already there and skips the download.

## Setup (one time, on the Windows PC that runs Raintree)

1. Install Python 3.11 or later from python.org. Tick "Add Python to PATH".
2. Open a terminal in this folder and run:
   `pip install -r requirements.txt`
3. Copy `recipe.example.json` to `recipe.json`.

## Teach it your screens

The example recipe uses placeholder control names. Replace them with the real ones.

1. Open Raintree and go to a daily note for a test patient.
2. Run `python autopilot.py inspect --recipe recipe.json`
3. Hover over each field, checkbox and tab. The terminal prints its target, for example
   `{"title": "97110", "control_type": "CheckBox"}`.
4. Paste that into the matching step in `recipe.json`. Prefer `auto_id` when it exists,
   because it stays the same when labels change.
5. If you need a full list, run `inspect --dump` to write `controls.txt`.
   It can contain patient data from the screen, so delete it afterwards.

**If Raintree runs through Citrix or Remote Desktop**, the inspector sees only one
large window. Use `image_click` steps instead: take a small screenshot of each
button or checkbox with Snipping Tool, save it in `images/`, and point the step at it.

## Test, then run

Always use a test patient first.

| Mode | What it does |
|---|---|
| `--mode dry` | Finds and outlines each control in green. Changes nothing. |
| `--mode step` | Asks before every action (default). |
| `--mode run` | Runs without prompts. Use only after the recipe is proven. |

```
python autopilot.py run --recipe recipe.json --note clipboard --mode dry
python autopilot.py run --recipe recipe.json --note clipboard --mode step
```

To stop at any time, press **Esc** (or move the mouse to the top-left corner of the main screen).

**Two monitors:** either screen works, including screens with different scaling. Put Raintree on one and the black Autopilot window on the other, so it never covers Raintree. Don't drag Raintree to the other screen while Autopilot is running.

## Starting a visit by patient name (recommended)

`recipe.visit-start-by-name.json` finds the patient on the schedule by first name and
last initial, opens the visit, **confirms that patient's name is showing before it
changes anything**, then checks **No FOTO needed** and picks **Not appropriate**.

```
python autopilot.py run --recipe recipe.visit-start-by-name.json --patient "John D" --mode dry
python autopilot.py run --recipe recipe.visit-start-by-name.json --patient "John D" --mode step
```

Leave out `--patient` and it asks you. The name is never saved or written to the log.
It matches both "John Doe" and "Doe, John". If two patients match, the mouse hovers
each one and you choose.

How it finds the name: it reads the schedule's text directly. If Raintree draws the
schedule as a picture, it reads a screenshot with the text reader built into Windows 10
and 11 instead. No administrator rights are needed; double-click **Update add-ons** once
to add it. If an IT person has installed Tesseract OCR, that is used as a backup.
Text reading happens on the laptop only; nothing is uploaded.

If the double-click has to land somewhere other than the name, set `offset`
(for example `[0, 20]` is 20 pixels below it).

## Your visit, step by step (recipe.visit-start-by-name.json)

Raintree draws its screens as pictures, so every step finds things by the words on screen:

0. Resets to the dashboard first, before every patient and after every note: from a note it
   presses **Esc** (never while the dashboard is showing), clicks the **(nn) Sign ...** tab, and
   checks that Draft Clinical Documents is showing. If Raintree asks to **abandon changes** after
   a finished note, it answers No, clicks Save again and retries; only if it asks again does it
   answer Yes, and that patient is flagged so you can check the note.
1. Finds the patient in the dashboard's **Draft Clinical Documents** list (the "(14) Sign ..."
   tab) and double-clicks their **Daily Note**. If there are several, it opens the earliest date first.
   It never opens anything from the **Signed Off** list beside it, and never clicks a sign
   button. If the dashboard isn't showing, it looks on the schedule instead.
2. Presses **OK** on every pop-up, one at a time, until the normal note shows on the **Histories**
   tab. Any new Raintree window over the note counts as a pop-up, whatever it says (Autopilot
   notes Raintree's normal windows just before opening the note). For each one it clicks the
   OK button itself (this works even if the pop-up isn't in front), then tries an OK it can read
   on screen. A pop-up with no OK (for example Yes / No) gets **Enter**, the same as a person
   pressing the default button, and **Esc** only if Enter didn't close it. It never clicks No,
   Cancel or Save. Pop-ups that appear later are closed the same way before each step.
   Keys are only sent to a Raintree pop-up, never to the note itself (Esc in a note leaves it)
   and never to another program; if something else, like Teams, is in front, Raintree is brought
   back to the front instead. If a pop-up says to complete prior notes, OK is pressed, and that
   patient is still reported as "a prior note must be completed first". Prompts drawn inside
   Raintree's own window are recognized by their wording as a backup. To add other button names
   Autopilot may click, set `popup_buttons` on that step in the recipe, for example `"Continue|Acknowledge"`;
   set `enter_first` to false to try Esc before Enter.
3. Confirms the patient's name is in the "Daily Note for ..." heading. Stops if not.
4. **Subjective** tab: checks **Foto not required** (scrolling down to it on a small screen), then
   clicks the **Reason** box and goes **4 rows down** to **Patient not appropriate for FOTO
   questionnaire**. It never tries other rows and never presses Esc inside a note; if it can't read
   the field to confirm, the patient shows as Check. Then it rewords **Subjective Comments** and
   starts it with the note's date. Rewording runs on the laptop and can take
   a minute; the app says so while it waits. If rewording fails, the rest of the note still gets done.
5. **Activities** tab (**Alt+A**): on each screen of the list, finds every row with Prev = Yes
   and an empty Done, selects their Done cells (click the first, **Ctrl+click** the others, and
   **Shift+click** to close a block only when the rows sit directly next to each other), then
   presses **Enter** once to mark them all Yes. It checks every row; any that didn't take are
   done one at a time with click + Enter. It scrolls to the bottom, then back to the top to check
   again. (A one-click-then-arrow-keys walk is also built in; set `keyboard_walk` to true to use it.)
6. **Assessment** tab: rewords **Daily Assessment Comments** and starts it with the note's date
   (the date of the draft it opened), replacing any older date at the start.
7. Only for patients set to **2: note + charges**: **Charges** tab, then **Transfer From
   Activities** (the orange button). If its label can't be read, it is found by its orange color,
   and only when it sits below Total Time and clearly above Post and Sign. Then:
8. Saves, then returns to the note: **Ctrl+S** opens the save page, Autopilot clicks **Save**, then
   **Save and Return to Note**, so the note is back on screen and saved. If Ctrl+S doesn't open the
   save page it presses **Esc** and clicks **Save** in the message that pops up, or uses the **Save in
   the top toolbar** if there is no message (never a Save inside the page, such as the one under Load
   Template). If it can't find **Save and Return to Note**, it uses **Save and Exit** instead so nothing
   is left unsaved, and that patient shows as **Check**. Then it leaves the saved note with **Esc**
   (answering a "save changes?" question with Save, never Don't Save) and is back on the dashboard.
   To go back to the old ending, set the recipe's last-step action to `save_and_exit`.

Text boxes are always fully selected (Ctrl+A) before rewording, and checked afterwards so no
old text is left behind. If one step doesn't work, the others are still done and the note is
saved; that patient shows as **Check** with the step to look at.

It never clicks Post and Sign. You review and sign.

## The Autopilot app (recommended)

Double-click **Raintree Autopilot** on your desktop (or `Start Floating Bar.bat` in this folder).

**The icon (update 49).** Autopilot has its own icon (`Raintree_Autopilot.ico`) on its window, its taskbar button,
the desktop shortcut and the Start menu. Each time it starts it checks the **Raintree Autopilot** shortcuts on the
desktop and in the Start menu, makes them if they're missing, and repairs them if the folder moved or the icon
changed (the log says what it did). No administrator rights are needed.

**To pin it to the taskbar:** start Autopilot, right-click its taskbar button, and choose **Pin to taskbar** (or
right-click the desktop shortcut, or find "Raintree Autopilot" in the Start menu, and pin it from there). The pinned
icon opens Autopilot itself, not Python. If you pinned it before update 49, that pin is Python's: unpin it and pin
again. Windows sometimes keeps showing an old icon for a minute; signing out and back in clears it.

- Type patients as first name and the start of the last name, separated by commas, and press
  **Add**: `Donna R`. If two patients share those letters, type more (`Donna Rev`); Autopilot
  stops for that entry and tells you which letters tell them apart, rather than guessing.
  Right-click a patient and choose **Delete** to take them off the list (or select the row and
  press the Delete key).
- Each patient row has its own dropdown: **1: note** (the default) or **2: note + charges**, which
  also goes to Charges and clicks Transfer From Activities before saving. In `queue.txt`, a `(2)`
  after a name means workflow 2, for example `Donna Rev (2)`.
- Choose what Start does in the box beside the Start button: **Run on its own**, **Ask me
  before each change**, or **Test only** (finds each patient on the dashboard and changes nothing).
- **Compact** (top right) folds the window down to the status lights, the mode and Start/Stop.
  **Expand** brings the list back. Dragging the window smaller shrinks the list; Start stays visible.
- Press **Start**. The window minimizes to the taskbar so it never covers Raintree, which
  Autopilot reads from the screen. It pops back up when it needs an answer and when the
  batch is finished, with a summary and each patient marked Done, Skipped (with the reason)
  or Not run.
- **Stop** (or Esc) stops after the current action. Right-click a patient for
  **Delete all finished** to clear Done patients.
- The lights at the top show whether Raintree is open, the text reader works, and
  rewording is available.

If you turn off **Hide while working**, keep the window on your other monitor, away from Raintree.

## When something goes wrong: what helps most

- **The run log.** On the Queue tab press **Copy log** (it hides patients' first names), and send it. Every step prints one line
  ("ok" or "FAIL" with the reason), including which Save buttons it saw when saving.
- **The Results and Errors tabs** show why each patient finished as Check or Skipped. Select the text and press Ctrl+C.
- **Check setup** on the screen that misbehaves (the Subjective tab, the save page): it reports what Autopilot can read there.
- **A screen recording** of one patient's run is very useful: it shows where the pointer goes. **Use a test patient or crop the
  recording to the Raintree window and keep real patient names out of it**: recordings show everything on screen. Windows
  can record with Win + Alt + R (saved in Videos > Captures). A short clip (1-3 minutes) as an .mp4 works.
- **A screenshot of the Subjective tab** (names covered) shows where the text box and the pain rating scale are.

## Updating without losing your settings

Your own settings live in **`settings.local.json`** in the Autopilot folder. Update ZIPs never contain that file, so an
update can't overwrite it. The recipe (`recipe.visit-start-by-name.json`) is the factory settings and *is* replaced by
every update; anything in your settings file wins over it.

**To install an update:**
1. Close the Autopilot window (✕ on the bar).
2. Right-click the new ZIP and choose **Extract All...** (or open it and drag its `Raintree_Autopilot` folder out).
3. Extract it over your existing Autopilot folder, and choose **Replace the files in the destination**.
4. Start it with `Start Floating Bar.bat` *from the Autopilot folder*. The panel's top row shows the update number,
   for example "update 49". Your settings, queue and today's history are untouched.

**What is in your settings file.** It's created the first time this version starts (keeping the Raintree program if one
was learned before). After that, these are saved there automatically:
- the Raintree program (learned on a run, or set with **Use ... as Raintree**),
- **Rewording: Standard / Light** (top row of the panel),
- where the window sits, whether it's expanded, and whether the Finished group and the log are open.

**To change any other setting**, copy just that part of the recipe into `settings.local.json`. Only `window`, `settings` and
`reword` can be changed this way, never the steps, so updated steps always come through. Open it in Notepad. Example:
```json
{
  "window": { "process": "Raintree.exe" },
  "settings": { "cue": { "letters": 3 }, "stuck_minutes": 2 },
  "reword": { "strength": "light" }
}
```
If the file is ever damaged, Autopilot ignores it and uses the recipe; delete it to start fresh.

## What's on the bar and in the panel

- **Status pill** (left): ● Ready, ● Running, ● Paused, or the first problem in words ("● Reader off"). Click it for each
  check's reason and **Run full diagnostic**.
- **During a run** the bar reads "3 of 7 · Donna R · Activities" with a thin progress line along its bottom edge, and the
  always-on-top banner says the same, so you rarely need to open the panel.
- **⚠ n** appears when patients need a look (Check or Skipped). Click it for the list: each with its reason in plain words,
  **Requeue** and **Copy details**, and **Requeue all skipped**.
- **Queue rows**: the name, a workflow badge (**Note** / **Note + charges**; click it to switch while waiting), a **+ Skip** /
  **Skip: MT** chip (click to choose), and for the running patient a step trail: "✓ Foto  ✓ Reason  ▶ Reword Subjective".
- **Errors** show plain words first and the details after, with **Requeue this patient**.
- **Double-click the dotted grip** to snap the bar to the top centre of the screen. Its place is remembered.
- **Results tab**: **Today's summary** (counts, who needs a look and why, everything today, ready to copy) and
  **Audit log**. Today's results are kept in the `history` folder, so closing or restarting the window doesn't lose them,
  and anyone still waiting stays in the queue: press Start to carry on.

## Audit log (no patient names)

For every note, Autopilot adds one line to `audit/YYYY-MM-DD.jsonl` in the Autopilot folder: the time, the update number,
the workflow, the note date, each step and whether it worked, how many activity rows were skipped, the charge totals it
read back, and short reason codes (such as `charges_zero`). Patients appear only as a code like `p-3f9a12c0`, the same
code for the same patient every time, which can't be turned back into a name. Days older than 90 are deleted
(`settings` > `audit` > `keep_days`).

## Rewording: Standard or Light

**Light** asks the model for small changes only (same sentences, same order, a few words swapped), so notes stay close to
your own wording. **Standard** rewords more freely. Both keep every fact, and the same safety checks apply. Choose it in the
panel's top row; it's saved in your settings.

## The window: collapse, move, and what to send when something goes wrong

- **No title bar.** The window has no Windows header; the bar itself is the window. Drag it by the **dotted grip** at its
  left end or by any empty part of the bar. **–** minimizes it to the taskbar and **✕** closes it. To bring the normal title
  bar back, set `ui` > `title_bar` to `true` in the recipe.
- **Collapse / Expand.** The button at the right of the bar (and **Collapse to bar** inside the panel) shrinks everything
  to just the bar: the patient box, workflow, the green check, Start and Stop, and the lights. Expand opens the panel again,
  in the same place.
- **Finished patients.** Patients that have already run are grouped under one line, "Finished (3): 2 Done, 1 Check". Click it to
  open or close the group; waiting and running patients are always shown above it.
- **Log.** Click "Log" (or **Show log**) to open or close the run log.
- **Reporting a problem.** **Copy log** copies the run log with patients' first names masked. **Check setup**, the light
  details and **Run full diagnostic** also produce text with no patient information. If you record your screen, use a test
  patient or only the part of the screen you need, because a recording shows whatever is on screen.

## Requeue: putting back people who were skipped in error

Anyone who was **Skipped**, **Not found** or **Not run** can be put back in the queue without retyping them:

- **Requeue skipped (n)** (Queue tab) puts back everyone skipped, not found or not run, in one click. People who finished
  fine (Done) or are saved with a Check are left alone.
- **↻ Requeue** on a patient's own row (in the "Finished" group) puts back just that one, including Check patients.
- **Right-click** a finished patient for **Requeue (same name)** or **Requeue as ...**.

When the reason says how to fix the name, for example "Two patients match. Add more letters, for example Donna Rev",
requeueing uses that longer name, which is the usual reason someone is skipped in error. Their workflow and Skip choices are
kept, they go to the end of the queue, and a patient who is already waiting is never added twice. Press Start to run them.

## Middle-click: how it reads the name

Press the wheel on a patient's line and Autopilot hands the click to a small helper that is already running, which takes a picture of
that row **at that moment**, so scrolling or changing the screen straight afterwards can't change which name is read. The picture
covers only the Raintree window (not other monitors) and ignores Autopilot's own windows, and the confirmation shows the full name it
read, for example "Added Donna R to the queue (read: Donna Revel)". If a name ever looks wrong, press **Test middle-click** and click that
row: it saves a picture marking where you clicked (red cross) and the row it read (green box) in the failure_shots folder.

## Always extract the ZIP first

Open a ZIP by right-clicking it and choosing **Extract All...**, then run things from the extracted folder. If you
double-click a file *inside* the ZIP, Windows copies out only that one file to a temporary folder, so Autopilot can't
find the rest of its files (the OCR and AI lights stay orange and nothing works). Autopilot now notices this at start-up
and says so, and the `.bat` files refuse to run from inside a ZIP. A new update goes over the old folder (choose Replace);
a new folder needs `setup.bat` run once.

## The three lights (RT / OCR / AI)

The small dots at the left of the Autopilot window show whether it is ready. **Click a dot** to see what it tests
and, if it is orange, exactly why (the same reason is written to the log). They are real tests, not decoration:

- **RT** (green = a Raintree window is open). Orange: open Raintree.
- **OCR** (green = Autopilot can read text off the screen; it runs `autopilot.py ocr-test`). Orange reasons it can
  give: an add-on is missing for the Python this window uses (run `setup.bat` in this folder), the Windows text reader
  isn't available, or the test timed out. While orange it retries every 30 seconds.
- **AI** (green = Ollama is running and the rewording model is installed). Orange: Ollama isn't running (open it from
  the Start menu, or run `ollama serve`), or the model is missing (run `ollama pull llama3.1:8b`). Everything except
  rewording works with this light orange.

**Most common cause of orange lights: running Autopilot from inside the ZIP.** When you double-click a file inside a
ZIP, Windows copies out only that one file to a temporary folder, so Autopilot can't find the rest of itself. Always
right-click the ZIP, choose **Extract All...**, and run `Start Floating Bar.bat` from the extracted folder (for a new
folder, run `setup.bat` there first). Autopilot now says so in a message window when it detects this, and the
launcher files stop with the same advice instead of failing silently.

**If a light stays orange and you can't tell why:** click the dot, then **Run full diagnostic** (or double-click
`diagnose.bat` in the Autopilot folder). It writes `diagnose_report.txt` and opens it: which add-ons are installed
(and their versions), whether the Windows text reader can start (and whether Windows has an OCR language), whether
Tesseract works, the Python in use, the display scaling, and whether Ollama and the rewording model are reachable.
It contains no patient information, so you can send the file as it is. The text in these windows can be highlighted
and copied with Ctrl+C; **Copy all** puts it on the clipboard, and if Windows blocks the clipboard it saves a file
and opens it instead. The OCR light is green if either the Windows text reader or Tesseract works.

If you extracted an update into a **new folder** instead of over the old one, run `setup.bat` there once, because
`python_path.txt` and the learned Raintree program live in the folder. Updates replace `recipe.visit-start-by-name.json`, but never `settings.local.json`,
which is where your own settings live (see "Updating without losing your settings").

## Safety checks that run on their own

**Hands-off guard.** While Autopilot works, a bar at the top of the screen says "AUTOPILOT RUNNING: please
don't touch the mouse or keyboard". If you do touch them (a key press, a click, the wheel, or a big sweep of
the mouse), Autopilot pauses at its next action, the bar turns amber, and a **Resume** button appears in the
Autopilot window. Look at Raintree, then press Resume (or Stop). That patient shows **Check** afterwards,
because the note may have been affected. Esc does not pause: it stops the run, as before. Using the Autopilot
window itself never counts. Windows marks input that Autopilot sends as its own, so only your real input
counts. Settings (`hands_off`): `enabled`, `move_pixels` (how far a sweep must be; 0 ignores mouse movement).

**Charge read-back (note + charges).** After Transfer From Activities, Autopilot reads **Total Time** and
**Units** from the Charges screen. Zero, or numbers it can't find, show the patient as **Check**; a
note + charges patient is never a plain **Done** without this confirmation. `charges_readback` in the recipe
holds the patterns it looks for (`total_time`, `units`); if your screen words them differently, edit those.
Set `eight_minute_rule` to true to also check units against the 8-minute rule (8-22 minutes = 1 unit,
23-37 = 2, and so on). Run **Check setup** on the Charges tab to see exactly what it reads.

**Cloned notes and invented details.** A reworded note is rejected and retried (the original is kept after a few
tries) if it names a body part, medicine or dose, or a number, that the original didn't. After rewording,
Autopilot compares the note with other patients' notes from the same day; a near-copy shows the patient as
**Check**. It remembers only a fingerprint of each note (in `similarity_cache.json`, emptied every day): no
readable text and no names. Settings (`similarity`): `enabled`, `max` (0.7 = 70% the same), `min_words`.

**Screen check.** When the Autopilot window opens, it warns if display scaling isn't 100% or Raintree isn't
maximized (Autopilot maximizes it when a run starts). Reading the screen is most reliable at 100%.

**Failure screenshots.** When a step fails, Autopilot saves a picture of the Raintree window in the
`failure_shots` folder (button **Screenshots** on the Errors tab). **These pictures show patient information**:
they stay on this computer, are never put in a log, and are deleted after 3 days (`failure_screenshots`:
`enabled`, `keep_days`, `folder`).

## Queue all drafts

On the Queue tab, **Queue all drafts** reads the Draft Clinical Documents list on the dashboard and queues
every patient with a Daily Note draft for **today**, as first name + as many letters of the last name as it takes
to tell them apart ("Donna Re" when "Donna Rand" is also on the list). Other document types and the Signed Off
list are ignored; patients already in the queue aren't added twice; a patient with two drafts is queued once.
Nothing starts until you press Start. Setting `queue_all` > `days`: 0 = today, 7 = the last 7 days, `"all"` =
every date. Middle-click still works for one-offs.

## Results tab

The **Results** tab lists every patient from the run with **Done**, **Check**, **Skipped** (or Not found / Not
run) and why, with counts at the top. Double-click a row to read it all, **Copy** puts it on the clipboard
(tab-separated), so you can review everything in one place before signing. It lasts while the window is open.

## Check setup (self-check)

**Check setup** (Queue tab) looks at Raintree and reports what Autopilot can see, **without clicking, typing or
changing anything**. Click it, switch to Raintree within 7 seconds, and show the screen to test; run it on the
schedule or sign-off list, on an open note (Charges tab), and on the save page. It reports: whether the text reader
works, the screen scaling, whether Raintree is found and maximized, which labels Autopilot relies on are on screen
(tabs, Foto, Prev/Done, Transfer From Activities, Total Time, Save and Return to Note, ...), whether the charge
read-back finds the numbers, how patient names appear ("Last, First" or "First Last", counts only), and the
buttons of any open pop-up and which one Autopilot would press. It never shows patient names or note text.
From the command line: `autopilot.py self-check --recipe recipe.visit-start-by-name.json --delay 7`.

## Skipping items for one patient (Skip list)

Some visits include something that shouldn't be marked Done. Each patient in the queue has a **Skip**
checkbox. Tick it and a drop-down appears, **Choose items**, where you tick everything to leave alone
for that patient. At the moment the list holds **MT (Manual therapy code)**. Then press Start as usual.

- For that patient, Autopilot marks Done on every other activity with Prev = Yes, but leaves the
  skipped rows exactly as they are, so they don't count as done and don't transfer to Charges.
  The step's result says what it left, for example "left 1 skipped (Manual Therapy)".
- A patient with a Skip list is marked **row by row** (reading each row's name) instead of the faster
  keyboard walk, which can't tell rows apart. It takes a little longer for that patient only.
- With workflow 2, Autopilot then checks the Charges list. If a skipped item still appears there, the
  patient shows **Check** and says so. Autopilot never deletes charges, so you remove it yourself.
- If you ticked an item but no matching activity (with Prev = Yes) was found, the patient shows
  **Check** ("nothing was skipped"). This is the safety net for a name that doesn't match what
  Raintree calls it.
- Unticking **Skip** clears the choices, so nothing is skipped by accident. The choices are saved in
  `queue.txt` and survive closing the window. You can also type them: `Deborah R (2) [skip MT]`
  (several: `[skip MT+Ice]`).
- If a skip item named for a patient isn't defined in the recipe, that patient is **not run** (Skipped,
  with the reason) rather than guessing.
- **Adding more items:** in the recipe, `settings` > `skip_options`, copy the MT block and give it its
  own `id`, `label` (what the drop-down shows) and `match` (words Autopilot looks for in the
  activity's name, such as `"ice|cold\\s*pack"`). The default for MT matches "Manual Therapy",
  "Manual Ther...", "MT" and 97140. If your list calls it something else, edit `match`.

## Adding a patient with one click (middle-click)

Keep the Autopilot window (Start Floating Bar) open anywhere on screen, then go to **Raintree** and
**middle-click** a patient's line on the schedule or the sign-off list, by pressing the scroll wheel in.
Autopilot reads the name on that line, adds it to the queue as first name + last initial (for
example "Donna R"), and shows "Added Donna R to the queue" in its window with a short beep. A patient
already in the queue is not added twice, and nothing starts running until you press Start.

- Only the **middle button** does this. Left and right clicks and the mouse's side buttons are never
  touched, so they keep doing whatever they normally do.
- It only reacts to clicks on Raintree. A middle-click in a browser (closing a tab, say) or any other
  program is ignored, and Raintree still receives the click as normal, so nothing is blocked.
- Click anywhere on the patient's line, though not on a blank line. It works with "Last, First" and
  "First Last".
- It needs no extra install and no administrator rights. If your security software blocks it, the
  window's log says "Mouse cue is off" and everything else works as before.
- **If a middle-click does nothing, press "Test middle-click"** (Queue tab), switch to Raintree and middle-click a
  patient's name within 25 seconds. It reports each stage: (1) did the click reach Autopilot, (2) what program and window
  was under the pointer and whether that counts as Raintree, (3) could a name be read from that row (names are masked in
  the report). If the window isn't recognized as Raintree it offers **Use <program> as Raintree**, which saves the
  program (the same setting a run learns). Clicks ignored because the window isn't Raintree are also written to the log,
  once per window. Patient names are never shown in full.
- Settings (recipe `settings` > `cue`): `enabled` (false turns it off), `letters` (how much of the
  last name to keep: 1 gives "Donna R", 3 gives "Donna Rev", useful if you often have two patients
  who share a first name and last initial), `beep`.
- To test the name reading on its own, run `autopilot.py read-name --recipe
  recipe.visit-start-by-name.json --x 600 --y 400` in the Autopilot folder; it reads the line at that
  screen position.

## If Autopilot gets stuck (Errors tab)

If nothing happens for **1 minute** (no step starts and nothing new is reported), Autopilot gives
up on that patient, writes the **patient name** and **what it was doing** on the **Errors** tab of
the Autopilot window, and moves on to the next patient. That patient shows as Skipped. Waiting
for you to answer a question doesn't count as stuck, and neither does the rewording model while
it thinks (it gets extra time, up to its own time limit). If Autopilot is frozen so hard it can't
move on, it ends the run 2 minutes later and the Errors tab still shows what happened.

Change the time with `stuck_minutes` in the recipe's `settings` (`0` turns it off) and the extra
wait before ending a frozen run with `stuck_grace_minutes` (default 2). If a slow computer causes
false alarms, raise `stuck_minutes` to 2 or 3. The Errors tab lives only while the window is open
(patient names are never written to `autopilot.log`); use **Copy** on that tab to keep a record.

## Running several patients in a row (batch)

1. Open the dashboard to its **(14) Sign ...** tab.
2. Double-click **Start batch** and type the patients separated by commas
   (`Donna R, Deborah R, Angelina P`), or press Enter to use `queue.txt`.
   **Edit queue** opens `queue.txt` in Notepad, one patient per line.
3. For each patient, in order, Autopilot opens their earliest Daily Note draft, runs every
   step, clicks **Save** (bottom right), and goes back to the dashboard before the next one.
4. If a note will not open, for example "please complete prior notes", it closes the message,
   goes back to the dashboard, and moves on to the next patient.
5. If a step fails partway, whatever was already changed is saved, and it moves on.
6. At the end it shows a summary (DONE / SKIPPED with the reason / NOT RUN). When the queue
   came from `queue.txt`, finished patients are removed, so only the ones to retry remain.

Press **Esc** to stop the whole batch. **Test batch (dry run)** only checks that every patient
can be found on the dashboard. Nothing is signed; review and sign each note yourself.

Tabs are only clicked in the note's row of tabs (scrolling the page up to them if needed), and
each tab must actually open before Autopilot carries on.

## How Autopilot sees Raintree

Where Raintree shares its controls with Windows' accessibility layer, Autopilot uses them directly:
the **Foto not required** checkbox (read, ticked and confirmed, even when scrolled out of view),
the **Reason** dropdown (chosen by name, or 4 rows down, and read back to confirm), and the
**Done / Prev** column headers in Activities (exact positions). Raintree's keyboard shortcuts are used
for the tabs (**Alt+S** Subjective, **Alt+A** Activities, **Alt+C** Charges; Assessment has no
shortcut, so it is clicked in the tab row) and for saving (**Ctrl+S** opens the save page; the buttons on it are clicked, and **F10**
saves and exits if Save and Return to Note can't be found). Each one is checked; if a shortcut doesn't work, Autopilot clicks instead.
Everything else (the dashboard, text box headings, and whether a row says Yes) is read from the screen. If the accessibility
route doesn't work for a step, Autopilot falls back to the screen; Show details says which was used.

## One-click run (no prompts)

Double-click **Start visit.bat**, type the patient's first name and last initial, and
press Enter. Autopilot then runs `recipe.visit-start-by-name.json` with no questions:

1. Opens that patient's visit from the schedule (stops if two patients match).
2. Confirms the patient's name is in the open note.
3. Subjective tab: checks **No FOTO needed** and picks **Not appropriate**.
4. Rewords the Subjective and Assessment text.
5. Activities: checks **Done** for every activity checked under **Previous**.

Use **Test visit (dry run).bat** first. It finds everything and shows the reworded
text, but clicks and changes nothing. Review the note in Raintree before you sign.

## Rewording Subjective and Assessment

Type the note date into the text as usual (for example `10/07/2026: ...`). Autopilot
reads the box, rewords it so it isn't a copy of the last note, and writes it back.
It keeps the same facts:

- Dates (including the one you typed) and the patient's name are swapped for
  placeholders before rewording and put back exactly afterwards. The name is never
  sent to the rewording model.
- Every number, left/right side and negation (no, denies, not) must survive. If a
  rewording drops any of them, it tries again, and after 3 tries it leaves your
  original text in place and says so.

Choose where the rewording happens in the recipe's `"reword"` section:

- **`"backend": "ollama"` (default).** Rewording runs on the laptop itself, so note text
  never leaves it. Install Ollama from ollama.com, then run `ollama pull llama3.1:8b`
  once. Ollama must be running when you start a visit.
- **`"backend": "anthropic"`.** Uses Claude over the internet. It reads more naturally,
  but the note text leaves the laptop, so your organization needs a HIPAA
  agreement (BAA) covering it first. Set the `ANTHROPIC_API_KEY` environment
  variable to your API key.

Rewording changes wording only. If something changed since last visit, update the text
yourself before running, so the note reflects today.

## Marking activities Done

The `check_done_column` step (already in both visit-start recipes) goes to the
Activities list and checks the **Done** box for each activity done on a previous visit.

1. It reads every row, scrolling down through long lists.
2. With `previous_header` set (it is, to the **Previous** column), only activities checked
   or filled in under Previous are marked. Rows already Done are left alone.
3. With `"confirm_list": false` (the default in the visit-start recipe) it marks them all
   without asking. Set it to `true` to see the list and skip any (for example `2,5`).
4. It checks each box and confirms it actually became checked. Anything that didn't
   change is reported by name.

```
  Mark these 5 activities as Done today?
     1. Bridges
     2. Clamshells
     3. Step ups
     4. Mini squats
     5. Bike
  Enter = mark all Done, or numbers to skip (e.g. 2,5 or 3-4), q = quit:
```

Setup: open a visit, run `inspect`, and hover over the Activities tab, the table, and
the Done, activity name and previous-visit column headers. Put what you see into
`grid`, `done_header`, `name_header` and `only_if_filled`. Add names to
`skip_activities` (for example `"(?i)ice|hot pack"`) for anything that should never be
marked automatically.

If the table can't be read (Citrix, or a grid drawn as a picture), Autopilot finds empty
Done boxes by picture instead. Save a tight screenshot of one empty Done box as
`images/done_unchecked.png`. With the text reader added it also reads each row's name
for the list; otherwise it asks one screen at a time. Setting `column` to
`[left, right]` (pixels from the window's left edge) limits the search to the Done
column, which avoids clicking look-alike boxes elsewhere.

Each activity marked Done is documented as performed today. If the patient skipped
one, uncheck it in Raintree before signing, or add it to `skip_activities`.

## Starting a visit from the yellow square (recipe.visit-start.json)

This recipe finds the visit whose note box shows the yellow square, double-clicks
it to open it, goes to the Subjective tab, checks **No FOTO needed** and picks
**Not appropriate** from the reason list. It needs no note file.

Set it up once:

1. Get the exact yellow. Run `python autopilot.py inspect --recipe recipe.visit-start.json --color`,
   hover over a yellow square, and copy the printed `"color": [r, g, b]` into the recipe.
2. Check the square size. If squares are missed, widen `min_size` and `max_size` (pixels).
   If the double-click must land beside the square rather than on it, set `offset`
   (for example `[40, 0]` is 40 pixels to the right).
3. Check the controls. Open a visit by hand, run `inspect`, and hover over the Subjective
   tab, the No FOTO needed box and the reason list. Fix those three targets if they differ.
4. If the note opens in its own window, set the `switch_window` `title_re` to that
   window's title. If it opens in the same window, leave the step; it is optional.

Run it:

```
python autopilot.py run --recipe recipe.visit-start.json --mode dry
python autopilot.py run --recipe recipe.visit-start.json --mode step
```

In dry mode the mouse moves to each active visit it finds and nothing is clicked.
`"pick"` controls which visit opens: `"ask"` hovers each one and asks you (default),
`"first"` opens the top one, and `"only"` opens it only when exactly one is active.

Raintree can be on either monitor. Keep the window size and Windows display scaling the same
as when you set up the color, since color finding depends on what is drawn on screen.

## Recipe reference

Actions: `focus_window`, `switch_window`, `double_click_patient`, `verify_patient`, `check_done_column`, `reword`, `click_color`, `double_click_color`, `click`, `double_click`, `check`, `uncheck`, `type`,
`select`, `key`, `image_click`, `wait`, `pause`.

Step options:
- `when`: run only if this intervention or field is in the note (`"ther-ex"`),
  or not in it (`"!ther-ex"`).
- `value`: text with placeholders. `{S}` `{O}` `{A}` `{P}` `{visitType}` `{dx}`
  `{min:ther-ex}` `{units:manual}` `{detail:gait}`.
- `append`: add to existing text instead of replacing it.
- `required`: set to `false` so a missing control is reported but does not stop the run.
- `timeout`: seconds to wait for the control.

Intervention ids: `ther-ex` 97110, `neuro` 97112, `manual` 97140, `ther-act` 97530,
`gait` 97116, `selfcare` 97535, `us` 97035, `estim` 97014, `modal` 97010.

## Safety built in

- Recipes that target sign, finalize, submit or attest controls are rejected.
- Checkboxes are verified after clicking. If the state did not change, the run stops.
- A required step that fails stops the run, so it never keeps clicking on the wrong screen.
- `autopilot.log` records step names and results, never note text.
- The clipboard is cleared when the run ends.

## Before using with real patients

Get approval from your IT or compliance team and check that automating the client is
allowed under your Raintree agreement. Autopilot acts under your own login.

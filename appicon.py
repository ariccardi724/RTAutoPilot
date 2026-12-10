"""
The Raintree Autopilot icon: on the window, the taskbar button, the desktop shortcut and the Start menu,
so the app can be pinned to the taskbar with its own icon (not Python's) and a pinned icon opens Autopilot.

How Windows decides (and what this file does about each):
  - Window and taskbar button icon: set on the window (Raintree_Autopilot.ico).
  - Taskbar grouping and pinning: by an "app ID". Without one, every Python program shares Python's ID, so
    pinning would pin "Python" and open nothing useful. This gives Autopilot its own ID, puts the same ID on
    its shortcuts, and tells the taskbar what a pinned icon should open (pythonw.exe autopilot_app.pyw).
  - Desktop and Start menu shortcuts: created or repaired at start-up (when the folder moves, or an update
    changes the icon). Nothing needs administrator rights.
Everything here is best effort: if any part isn't possible on this PC, Autopilot works exactly as before.
"""
import os
import subprocess
import sys
from pathlib import Path

APP_ID = "IvyRehab.RaintreeAutopilot"
NAME = "Raintree Autopilot"
ICON_NAME = "Raintree_Autopilot.ico"
# System.AppUserModel.* property keys (propkey.h), in case pywin32's pscon doesn't list them
_FMTID = "{9F4C2855-9F79-4B39-A8D0-E1D42DE1D5F3}"
_PID = {"RelaunchCommand": 2, "RelaunchIconResource": 3, "RelaunchDisplayNameResource": 4, "ID": 5}


def icon_path(here):
    here = Path(here)
    for name in (ICON_NAME, "app.ico"):
        if (here / name).exists():
            return here / name
    return None


def _pywin32():
    try:
        import pythoncom  # noqa: F401
        from win32com.propsys import propsys  # noqa: F401
        from win32com.shell import shell  # noqa: F401
        return True
    except Exception:
        return False


def _key(name):
    from win32com.propsys import pscon
    k = getattr(pscon, "PKEY_AppUserModel_" + name, None)
    if k is not None:
        return k
    import pywintypes
    return (pywintypes.IID(_FMTID), _PID[name])


def _pv(text):
    import pythoncom
    from win32com.propsys import propsys
    return propsys.PROPVARIANTType(text, pythoncom.VT_LPWSTR)


def use_own_app_id():
    """Call before the first window opens. Only when the shortcuts can carry the same ID (pywin32), so the
    taskbar never ends up with an ID nothing else knows about."""
    if sys.platform != "win32" or not _pywin32():
        return False
    try:
        import ctypes
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(APP_ID)
        return True
    except Exception:
        return False


def pythonw_for(exe=None):
    exe = Path(exe or sys.executable)
    w = exe.with_name("pythonw.exe")
    return str(w if w.exists() else exe)


def launch_command(here, pythonw):
    return f'"{pythonw}" "{Path(here) / "autopilot_app.pyw"}"'


def apply_to_window(root, here, pythonw):
    """The icon on this window (and every pop-up window it opens), plus what a pinned taskbar icon opens."""
    ico = icon_path(here)
    if ico is None:
        return "no icon file"
    try:
        root.iconbitmap(default=str(ico))   # default=: every Toplevel gets it too
    except Exception:
        try:
            root.iconbitmap(str(ico))
        except Exception:
            pass
    if sys.platform != "win32" or not _pywin32():
        return "icon set"
    try:
        import ctypes
        from win32com.propsys import propsys
        root.update_idletasks()
        hwnd = ctypes.windll.user32.GetParent(root.winfo_id()) or root.winfo_id()
        store = propsys.SHGetPropertyStoreForWindow(hwnd, propsys.IID_IPropertyStore)
        store.SetValue(_key("RelaunchCommand"), _pv(launch_command(here, pythonw)))
        store.SetValue(_key("RelaunchDisplayNameResource"), _pv(NAME))
        store.SetValue(_key("RelaunchIconResource"), _pv(f"{ico},0"))
        store.SetValue(_key("ID"), _pv(APP_ID))
        store.Commit()
        return "icon and taskbar pinning set"
    except Exception as e:
        return f"icon set (taskbar details not set: {e})"


def _folders():
    from win32com.shell import shell, shellcon
    out = []
    for csidl in (shellcon.CSIDL_DESKTOPDIRECTORY, shellcon.CSIDL_PROGRAMS):   # Desktop (OneDrive too) and Start menu
        try:
            out.append(Path(shell.SHGetFolderPath(0, csidl, 0, 0)))
        except Exception:
            pass
    return out


def _shortcut_ok(path, want):
    """Does the shortcut already open this Autopilot folder, with this icon and app ID?"""
    import pythoncom
    from win32com.propsys import propsys
    from win32com.shell import shell
    link = pythoncom.CoCreateInstance(shell.CLSID_ShellLink, None, pythoncom.CLSCTX_INPROC_SERVER, shell.IID_IShellLink)
    link.QueryInterface(pythoncom.IID_IPersistFile).Load(str(path))
    target = link.GetPath(shell.SLGP_RAWPATH)[0]
    icon, _ = link.GetIconLocation()
    try:
        app_id = link.QueryInterface(propsys.IID_IPropertyStore).GetValue(_key("ID")).GetValue()
    except Exception:
        app_id = None
    same = lambda a, b: os.path.normcase(os.path.abspath(a or "")) == os.path.normcase(os.path.abspath(b or ""))
    return (same(target, want["target"]) and link.GetArguments() == want["args"] and same(icon, want["icon"])
            and app_id == APP_ID)


def _write_shortcut(path, want):
    import pythoncom
    from win32com.propsys import propsys
    from win32com.shell import shell
    link = pythoncom.CoCreateInstance(shell.CLSID_ShellLink, None, pythoncom.CLSCTX_INPROC_SERVER, shell.IID_IShellLink)
    link.SetPath(want["target"])
    link.SetArguments(want["args"])
    link.SetWorkingDirectory(want["folder"])
    link.SetIconLocation(want["icon"], 0)
    link.SetDescription("Raintree Autopilot: daily notes and Co-Sign for Raintree")
    store = link.QueryInterface(propsys.IID_IPropertyStore)
    store.SetValue(_key("ID"), _pv(APP_ID))
    store.Commit()
    link.QueryInterface(pythoncom.IID_IPersistFile).Save(str(path), 0)


def ensure_shortcuts(here, pythonw):
    """Desktop and Start menu shortcuts named 'Raintree Autopilot', with the icon, pointing at this folder.
    Made if missing, repaired if they point somewhere else or use the old icon. Returns a line for the log."""
    if sys.platform != "win32":
        return "shortcuts: not Windows"
    ico = icon_path(here)
    if ico is None:
        return "shortcuts: icon file missing"
    want = {"target": pythonw, "args": f'"{Path(here) / "autopilot_app.pyw"}"', "folder": str(here), "icon": str(ico)}
    if not _pywin32():
        return _ensure_desktop_powershell(want)
    import pythoncom
    try:
        pythoncom.CoInitialize()
    except Exception:
        pass
    done, kept, failed = [], [], []
    for folder in _folders():
        path = folder / f"{NAME}.lnk"
        where = "Start menu" if "Programs" in str(folder) or "Start Menu" in str(folder) else "desktop"
        try:
            if path.exists() and _shortcut_ok(path, want):
                kept.append(where)
                continue
            folder.mkdir(parents=True, exist_ok=True)
            _write_shortcut(path, want)
            done.append(where)
        except Exception as e:
            failed.append(f"{where} ({e})")
    bits = []
    if done:
        bits.append("made/updated on the " + " and ".join(done))
    if kept:
        bits.append("already right on the " + " and ".join(kept))
    if failed:
        bits.append("couldn't write: " + ", ".join(failed))
    return "Shortcuts: " + "; ".join(bits) + "."


def _ensure_desktop_powershell(want):
    """No pywin32: a desktop shortcut with the icon (no app ID, so pinning shows it as Python)."""
    ps = ("$d=[Environment]::GetFolderPath('Desktop'); $p=Join-Path $d '" + NAME + ".lnk'; "
          "$w=New-Object -ComObject WScript.Shell; $s=$w.CreateShortcut($p); "
          f"if ($s.TargetPath -ne '{want['target']}' -or $s.IconLocation -ne '{want['icon']},0') {{ "
          f"$s.TargetPath='{want['target']}'; $s.Arguments='{want['args']}'; $s.WorkingDirectory='{want['folder']}'; "
          f"$s.IconLocation='{want['icon']},0'; $s.Save(); 'made' }} else {{ 'kept' }}")
    try:
        out = subprocess.run(["powershell", "-NoProfile", "-Command", ps], capture_output=True, text=True, timeout=20,
                             creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        return "Shortcuts: desktop " + (out.stdout.strip() or "checked") + " (no taskbar app ID: pywin32 missing)."
    except Exception as e:
        return f"Shortcuts: couldn't write the desktop shortcut ({e})."

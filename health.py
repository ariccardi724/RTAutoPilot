"""What the three status lights test, and a plain-English reason when one is orange.

RT  : is a Raintree window open?
OCR : can Autopilot read text off the screen? (runs 'autopilot.py ocr-test')
AI  : is the rewording model reachable? (Ollama running and the model installed, or the Anthropic key set)

Every check returns (ok, reason). Nothing here reads patient data.
"""
import json
import os
import re
import socket
import subprocess
import urllib.error
import urllib.request


def check_reword(cfg, env=None, timeout=3.0):
    """(ok, reason) for the rewording model."""
    env = os.environ if env is None else env
    if (cfg.get("backend") or "ollama") == "anthropic":
        if env.get("ANTHROPIC_API_KEY"):
            return True, "Rewording uses the Anthropic service (the key is set). Note text leaves this computer."
        return False, "The recipe is set to the Anthropic service, but ANTHROPIC_API_KEY is not set on this computer. See the README."
    url = (cfg.get("ollama_url") or "http://localhost:11434").rstrip("/")
    model = cfg.get("ollama_model") or "llama3.1:8b"
    try:
        with urllib.request.urlopen(url + "/api/tags", timeout=timeout) as r:
            data = json.loads(r.read().decode("utf-8", "replace"))
    except (urllib.error.URLError, ConnectionError, socket.timeout, TimeoutError) as e:
        why = getattr(e, "reason", e)
        return False, (f"Ollama is not answering at {url} ({why}). Open Ollama from the Start menu (or run 'ollama serve' in a "
                       "Command Prompt) and wait a few seconds. Rewording needs it; everything else works without it.")
    except Exception as e:
        return False, f"Ollama at {url} gave an answer Autopilot could not read ({e})."
    names = [m.get("name", "") for m in data.get("models", []) if isinstance(m, dict)]
    if any(n == model or n.startswith(model + ":") for n in names):
        return True, f"Ollama is running and the model {model} is installed."
    have = ", ".join(names[:4]) or "none"
    return False, (f"Ollama is running, but the rewording model '{model}' is not installed (installed: {have}). "
                   f"In a Command Prompt run:  ollama pull {model}")


def explain_reader_output(text, python_exe=""):
    """Turn what 'autopilot.py ocr-test' printed into a plain reason."""
    text = (text or "").strip()
    m = re.search(r"No module named ['\"]?([\w.\-]+)", text)
    if m:
        return (f"A needed add-on ('{m.group(1)}') is missing for the Python this window uses"
                f"{' (' + python_exe + ')' if python_exe else ''}. Run setup.bat in this folder, or 'Update add-ons'.")
    if re.search(r"Python 3 not found|is not recognized", text):
        return "Python was not found. Run setup.bat in this folder."
    if "Tesseract did not work either" in text:
        tail = text.split("Tesseract did not work either:", 1)[1].strip().splitlines()[0][:200]
        return ("Neither text reader works. The Windows reader is unavailable (run setup.bat, and check Windows has an OCR language) "
                f"and Tesseract failed: {tail}. Install Tesseract, or fix tesseract_cmd in the recipe.")
    if "not available on this laptop" in text:
        return ("The Windows text reader is not available here (it needs Windows 10 or 11 and the 'winrt' add-ons from setup.bat). "
                "Autopilot falls back to Tesseract if that is installed, but check setup.bat finished.")
    if "did not work" in text:
        line = next((ln.strip() for ln in text.splitlines() if "did not work" in ln), "")
        return line[:300] or "The Windows text reader raised an error."
    last = [ln.strip() for ln in text.splitlines() if ln.strip()][-3:]
    return ("The text-reader test failed: " + " | ".join(last))[:400] if last else "The text-reader test failed without saying why."


def check_reader(python_exe, script, cwd, timeout=90, recipe_path=None):
    """(ok, reason): runs the text-reader self-test in a separate process."""
    cmd = [python_exe, script, "ocr-test"] + (["--recipe", recipe_path] if recipe_path else [])
    try:
        r = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, timeout=timeout,
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except subprocess.TimeoutExpired:
        return False, f"The text-reader test took longer than {timeout} seconds (the laptop may be busy). It will be retried."
    except FileNotFoundError:
        return False, f"Python was not found at {python_exe}. Run setup.bat in this folder."
    except Exception as e:
        return False, f"The text-reader test could not start: {e}"
    out = ((r.stdout or "") + "\n" + (r.stderr or "")).strip()
    if r.returncode == 0:
        line = next((ln.strip() for ln in reversed(out.splitlines()) if ln.strip()), "Text reader is working.")
        return True, line
    return False, explain_reader_output(out, python_exe)


def check_raintree(titles, title_re="raintree"):
    """(ok, reason) from the visible window titles."""
    try:
        rx = re.compile(title_re, re.I)
    except re.error:
        rx = re.compile("raintree", re.I)
    if any(rx.search(t) and "autopilot" not in t.lower() for t in titles):
        return True, "A Raintree window is open."
    return False, "No Raintree window is open (Autopilot looks for a window titled like: %s). Open Raintree to the schedule." % title_re

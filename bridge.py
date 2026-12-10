"""
Raintree Autopilot - Local Web Bridge (bridge.py)

Connects raintree_autopilot.html to autopilot.py (--ui-pipe) over local HTTP + SSE.
Supports continuous Flight mode: add patients with the Green Check while flying,
and Autopilot keeps completing notes off the Dashboard Sign-Off page until Red Stop.

Usage:
    python bridge.py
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
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

HERE = Path(__file__).resolve().parent
HTML_FILE = HERE / "raintree_autopilot.html"
RECIPE_FILE = HERE / "recipe.visit-start-by-name.json"
LOCAL_FILE = HERE / "settings.local.json"   # your own settings; updates never include this file


def _merge(base, over):
    out = dict(base or {})
    for k, v in (over or {}).items():
        out[k] = _merge(out[k], v) if isinstance(v, dict) and isinstance(out.get(k), dict) else v
    return out


def merged_recipe():
    """The recipe with your own settings (window, settings, reword) laid over it."""
    recipe = json.loads(RECIPE_FILE.read_text(encoding="utf-8"))
    try:
        local = json.loads(LOCAL_FILE.read_text(encoding="utf-8"))
    except Exception:
        local = {}
    return _merge(recipe, {k: v for k, v in (local or {}).items() if k in ("window", "settings", "reword")})
QUEUE_FILE = HERE / "queue.txt"
STOP_FILE = HERE / "stop.flag"
HOST = "127.0.0.1"
PORT = 8765

FORBIDDEN = re.compile(r"\b(sign|signature|finali[sz]e|submit|e-?sign|attest)\b", re.I)


def python_for_worker():
    exe = Path(sys.executable)
    if exe.exists():
        return str(exe)
    saved = HERE / "python_path.txt"
    if saved.exists():
        return saved.read_text(encoding="utf-8").strip()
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


class BridgeState:
    def __init__(self):
        self.lock = threading.Lock()
        self.proc = None
        self.running = False
        self.clients = []
        self.reader_cache = None

    def broadcast(self, event_obj):
        payload = f"data: {json.dumps(event_obj)}\n\n".encode("utf-8")
        with self.lock:
            dead = []
            for q in self.clients:
                try:
                    q.put_nowait(payload)
                except Exception:
                    dead.append(q)
            for q in dead:
                self.clients.remove(q)

    def check_raintree(self):
        try:
            rx = re.compile(
                merged_recipe()["window"].get("title_re", "raintree"),
                re.I,
            )
        except Exception:
            rx = re.compile("raintree", re.I)
        found = any(rx.search(t) and "autopilot" not in t.lower() for t in window_titles())
        return {"ok": found, "note": "" if found else "not open"}

    def check_reader(self, force=False):
        if self.reader_cache is not None and not force:
            return self.reader_cache
        try:
            r = subprocess.run(
                [python_for_worker(), str(HERE / "autopilot.py"), "ocr-test"],
                cwd=str(HERE),
                capture_output=True,
                text=True,
                timeout=60,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            self.reader_cache = {"ok": r.returncode == 0, "note": "" if r.returncode == 0 else "check OCR"}
        except Exception as e:
            self.reader_cache = {"ok": False, "note": str(e)[:40]}
        return self.reader_cache

    def check_reword(self):
        try:
            cfg = merged_recipe().get("reword", {})
        except Exception:
            cfg = {}
        if cfg.get("backend", "ollama") == "anthropic":
            ok = bool(os.environ.get("ANTHROPIC_API_KEY"))
            return {"ok": ok, "note": "" if ok else "no API key"}
        try:
            url = cfg.get("ollama_url", "http://localhost:11434") + "/api/tags"
            with urllib.request.urlopen(url, timeout=1.5):
                return {"ok": True, "note": ""}
        except Exception:
            return {"ok": False, "note": "start Ollama"}

    def start_one(self, patient_str, mode, client_id=None):
        with self.lock:
            if self.running:
                return False, "Autopilot is already running a patient."
            try:
                STOP_FILE.unlink()
            except FileNotFoundError:
                pass
            cmd = [
                python_for_worker(),
                str(HERE / "autopilot.py"),
                "batch",
                "--recipe", str(RECIPE_FILE),
                "--patients", patient_str,
                "--mode", mode,
                "--ui-pipe",
                "--stop-file", str(STOP_FILE),
            ]
            env = dict(os.environ, PYTHONIOENCODING="utf-8", PYTHONUNBUFFERED="1")
            try:
                self.proc = subprocess.Popen(
                    cmd,
                    cwd=str(HERE),
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    text=True,
                    encoding="utf-8",
                    env=env,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )
            except Exception as e:
                return False, f"Could not launch autopilot.py: {e}"
            self.running = True
            threading.Thread(target=self._read_loop, args=(client_id,), daemon=True).start()
            return True, "started"

    def _read_loop(self, client_id):
        proc = self.proc
        try:
            for line in proc.stdout:
                line = line.rstrip("\n")
                try:
                    msg = json.loads(line)
                except ValueError:
                    msg = {"t": "log", "m": line}
                if client_id is not None:
                    msg["cid"] = client_id
                self.broadcast(msg)
            rc = proc.wait()
        except Exception as e:
            self.broadcast({"t": "log", "m": f"Bridge reader error: {e}"})
            rc = 1
        with self.lock:
            self.running = False
            self.proc = None
        stopped = STOP_FILE.exists()
        try:
            STOP_FILE.unlink()
        except FileNotFoundError:
            pass
        self.broadcast({"t": "exit", "code": rc, "cid": client_id, "stopped": stopped})

    def send_answer(self, value):
        with self.lock:
            if not self.proc or not self.proc.stdin:
                return False
            try:
                self.proc.stdin.write(json.dumps({"answer": value}) + "\n")
                self.proc.stdin.flush()
                return True
            except Exception:
                return False

    def stop(self):
        STOP_FILE.write_text("stop", encoding="utf-8")
        def _killer(p):
            time.sleep(15)
            if p and p.poll() is None:
                try:
                    p.kill()
                except Exception:
                    pass
        with self.lock:
            if self.proc:
                threading.Thread(target=_killer, args=(self.proc,), daemon=True).start()


STATE = BridgeState()


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        pass

    def _cors(self):
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")

    def _json(self, code, obj):
        body = json.dumps(obj).encode("utf-8")
        self.send_response(code)
        self._cors()
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _read_body(self):
        length = int(self.headers.get("Content-Length", "0") or 0)
        raw = self.rfile.read(length) if length else b"{}"
        return json.loads(raw.decode("utf-8"))

    def do_OPTIONS(self):
        self.send_response(204)
        self._cors()
        self.end_headers()

    def do_GET(self):
        path = self.path.split("?")[0]
        if path in ("/", "/index.html", "/raintree_autopilot.html"):
            if not HTML_FILE.exists():
                self._json(404, {"error": "raintree_autopilot.html not found"})
                return
            data = HTML_FILE.read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
            return

        if path == "/api/status":
            force_ocr = "force_ocr=1" in self.path
            self._json(200, {
                "bridge": True,
                "running": STATE.running,
                "raintree": STATE.check_raintree(),
                "reader": STATE.check_reader(force=force_ocr),
                "reword": STATE.check_reword(),
            })
            return

        if path == "/api/queue":
            text = QUEUE_FILE.read_text(encoding="utf-8") if QUEUE_FILE.exists() else ""
            self._json(200, {"text": text})
            return

        if path == "/api/recipe":
            text = RECIPE_FILE.read_text(encoding="utf-8") if RECIPE_FILE.exists() else "{}"
            self._json(200, {"text": text})
            return

        if path == "/api/events":
            self.send_response(200)
            self._cors()
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Connection", "keep-alive")
            self.end_headers()
            q = queue.Queue()
            with STATE.lock:
                STATE.clients.append(q)
            try:
                self.wfile.write(b": connected\n\n")
                self.wfile.flush()
                while True:
                    try:
                        chunk = q.get(timeout=15)
                        self.wfile.write(chunk)
                        self.wfile.flush()
                    except queue.Empty:
                        self.wfile.write(b": ping\n\n")
                        self.wfile.flush()
            except Exception:
                pass
            finally:
                with STATE.lock:
                    if q in STATE.clients:
                        STATE.clients.remove(q)
            return

        self._json(404, {"error": "not found"})

    def do_POST(self):
        path = self.path.split("?")[0]
        try:
            body = self._read_body()
        except Exception as e:
            self._json(400, {"error": f"Invalid JSON: {e}"})
            return

        if path == "/api/queue":
            QUEUE_FILE.write_text(body.get("text", ""), encoding="utf-8")
            self._json(200, {"ok": True})
            return

        if path == "/api/recipe":
            text = body.get("text", "")
            try:
                parsed = json.loads(text)
            except Exception as e:
                self._json(400, {"error": f"Invalid recipe JSON: {e}"})
                return
            for idx, st in enumerate(parsed.get("steps", []) + parsed.get("after_each_note", []), 1):
                searchable = " ".join(str(v) for v in st.get("target", {}).values()) + " " + " ".join(
                    str(st.get(k, "")) for k in ("image", "text", "label", "option", "heading")
                )
                if FORBIDDEN.search(searchable):
                    self._json(400, {"error": f"Safety block: step {idx} targets a sign/finalize/submit control."})
                    return
            RECIPE_FILE.write_text(json.dumps(parsed, indent=2), encoding="utf-8")
            self._json(200, {"ok": True})
            return

        if path == "/api/start":
            patients_str = body.get("patients", "")
            mode = body.get("mode", "dry")
            cid = body.get("cid")
            if mode not in ("run", "step", "dry"):
                self._json(400, {"error": "Invalid mode"})
                return
            ok, msg = STATE.start_one(patients_str, mode, client_id=cid)
            self._json(200 if ok else 409, {"ok": ok, "message": msg})
            return

        if path == "/api/answer":
            ok = STATE.send_answer(body.get("answer", ""))
            self._json(200 if ok else 400, {"ok": ok})
            return

        if path == "/api/stop":
            STATE.stop()
            self._json(200, {"ok": True})
            return

        if path == "/api/reword":
            try:
                cfg = merged_recipe().get("reword", {})
            except Exception:
                cfg = {}
            url = cfg.get("ollama_url", "http://localhost:11434") + "/api/generate"
            payload = {
                "model": body.get("model", cfg.get("ollama_model", "llama3.1:8b")),
                "system": body.get("system", ""),
                "prompt": body.get("prompt", ""),
                "stream": False,
                "options": {"temperature": float(body.get("temperature", 0.6))},
            }
            try:
                req = urllib.request.Request(
                    url,
                    data=json.dumps(payload).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                )
                with urllib.request.urlopen(req, timeout=180) as r:
                    resp = json.load(r).get("response", "").strip()
                self._json(200, {"ok": True, "response": resp})
            except Exception as e:
                self._json(502, {"ok": False, "error": f"Ollama error: {e}"})
            return

        self._json(404, {"error": "not found"})


def main():
    server = ThreadingHTTPServer((HOST, PORT), Handler)
    print(f"Raintree Autopilot Bridge running at http://{HOST}:{PORT}", flush=True)
    print("Keep this window open while using the web floating bar. Press Ctrl+C to stop.", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nBridge stopped.")


if __name__ == "__main__":
    main()

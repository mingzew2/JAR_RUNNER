#!/usr/bin/env python3
"""
jar_launcher.py  —  Cross-platform JAR launcher (Windows / macOS / Linux / ChromeOS)
─────────────────────────────────────────────────────────────────────────────────────
Usage:
    python jar_launcher.py          # opens index.html in your default browser

What it does
────────────
• Finds a free port on 127.0.0.1 (never reachable outside your machine)
• Serves index.html (same folder) at /  — injects the port so the page can call back
• Provides a tiny HTTP/JSON API:
      GET  /state           → current status JSON
      GET  /pick_jar        → open native file dialog, return chosen path
      GET  /pick_manifest   → open native file dialog, load JSON, return path
      GET  /install         → start OpenJDK 21 download+install in background
      GET  /kill            → terminate running JAR process
      GET  /output          → Server-Sent Events stream of JAR stdout/stderr
      POST /launch  {jar}   → start the JAR (GUI or CLI)
• tkinter file dialogs are always dispatched to the MAIN thread (hard requirement on macOS)
• Browser opens only after the server is confirmed listening (no race condition)
• ThreadingMixIn lets SSE connections and API calls run in parallel

JAR types
─────────
• CLI JARs  → stdout/stderr captured and streamed to the browser via SSE
• GUI JARs  → window opens natively on the desktop (cannot be embedded in a browser)
              stdout/stderr still streamed to the browser if the JVM produces any

Cross-platform notes
────────────────────
• Windows   : file picker via tkinter; Java installer is an MSI run with msiexec /passive
• macOS      : file picker via tkinter (must be main thread); installer opens .pkg with `open`
• Linux      : file picker via tkinter (install python3-tk if missing); installer extracts tarball
• ChromeOS  : runs inside the Linux (Crostini) container — same as Linux path
              tkinter may need:  sudo apt install python3-tk
"""

import os, sys, json, platform, subprocess, threading, tempfile
import socket, time, queue, urllib.request, http.server, socketserver
import webbrowser, shlex

# ── Platform detection ─────────────────────────────────────────────────────────
OS      = platform.system()          # 'Windows' | 'Darwin' | 'Linux'
IS_WIN  = OS == "Windows"
IS_MAC  = OS == "Darwin"
IS_LIN  = OS == "Linux"              # includes ChromeOS/Crostini

HERE  = os.path.dirname(os.path.abspath(__file__))
INDEX = os.path.join(HERE, "index.html")

# ── OpenJDK 21 download URLs ───────────────────────────────────────────────────
_JDK_BASE = (
    "https://download.java.net/java/GA/jdk21.0.2/"
    "f2283984656d49d69e91c558476027ac/13/GPL/"
)
JAVA_URLS = {
    "Windows": _JDK_BASE + "openjdk-21.0.2_windows-x64_bin.msi",
    "Darwin":  _JDK_BASE + "openjdk-21.0.2_macos-x64_bin.pkg",
    "Linux":   _JDK_BASE + "openjdk-21.0.2_linux-x64_bin.tar.gz",
}

# ── Shared app state ───────────────────────────────────────────────────────────
state: dict = {
    "phase":    "checking",   # checking|idle|running|downloading|installing|error
    "java_ok":  False,
    "java_ver": "",
    "progress": 0,
    "message":  "",
}

# ── SSE output ring-buffer ─────────────────────────────────────────────────────
_out_lines:   list  = []
_out_lock:    threading.Lock   = threading.Lock()
_out_waiters: list  = []        # one threading.Event per open SSE connection
MAX_LINES = 2000

def _push(line: str):
    """Append a line to the output buffer and wake all SSE listeners."""
    with _out_lock:
        _out_lines.append(line)
        if len(_out_lines) > MAX_LINES:
            _out_lines.pop(0)
        for ev in _out_waiters:
            ev.set()

# ── Main-thread file-picker queue ─────────────────────────────────────────────
# tkinter's Tk() / filedialog MUST be called from the main thread on macOS,
# and is also safer on Windows/Linux from the main thread.
_pick_q: queue.Queue = queue.Queue()

def _pick_main(title: str, filetypes: list) -> str:
    """Open a native OS file dialog. Called ONLY from the main thread."""
    # ── try tkinter first (stdlib on Windows/Mac, apt package on Linux) ──
    try:
        import tkinter as tk
        from tkinter import filedialog
        root = tk.Tk()
        root.withdraw()
        root.lift()
        # -topmost works on Windows and most Linux WMs; harmless on others
        try:
            root.attributes("-topmost", True)
        except Exception:
            pass
        path = filedialog.askopenfilename(title=title, filetypes=filetypes)
        root.destroy()
        return path or ""
    except Exception as tk_err:
        pass

    # ── fallback: zenity (common on GNOME / ChromeOS Crostini) ──
    if IS_LIN:
        ft_args = []
        for label, pat in filetypes:
            if pat != "*.*":
                ft_args += ["--file-filter", f"{label} | {pat}"]
        try:
            r = subprocess.run(
                ["zenity", "--file-selection", f"--title={title}"] + ft_args,
                capture_output=True, text=True, timeout=120
            )
            return r.stdout.strip()
        except Exception:
            pass

    # ── last resort: terminal prompt ──
    print(f"\n  [JAR Launcher] GUI file picker unavailable.")
    print(f"  Please type the path manually ({title}):")
    try:
        return input("  Path: ").strip().strip('"').strip("'")
    except EOFError:
        return ""

def pick(title: str, filetypes: list) -> str:
    """Called from any HTTP-handler thread — queues work to the main thread."""
    box  = {"path": ""}
    done = threading.Event()
    _pick_q.put((title, filetypes, box, done))
    done.wait(timeout=120)
    return box["path"]

# ── Java detection ─────────────────────────────────────────────────────────────
def _java_binary() -> str:
    """
    Return the path to a java binary.
    Checks $JAVA_HOME/bin/java first, then falls back to PATH.
    """
    jhome = os.environ.get("JAVA_HOME", "")
    if jhome:
        candidate = os.path.join(jhome, "bin", "java" + (".exe" if IS_WIN else ""))
        if os.path.isfile(candidate):
            return candidate
    return "java"      # rely on PATH

def detect_java() -> bool:
    java = _java_binary()
    try:
        r = subprocess.run(
            [java, "-version"],
            capture_output=True, text=True, timeout=10
        )
        ver = (r.stderr or r.stdout).split("\n")[0].strip()
        if ver:
            state.update({"java_ok": True, "java_ver": ver, "phase": "idle"})
            return True
    except (FileNotFoundError, subprocess.TimeoutExpired, PermissionError):
        pass
    state.update({"java_ok": False, "phase": "idle", "message": ""})
    return False

# ── Java installation ──────────────────────────────────────────────────────────
def install_java():
    url = JAVA_URLS.get(OS)
    if not url:
        state.update({"phase": "error",
                      "message": f"No OpenJDK installer available for '{OS}'"})
        return

    ext = url.rsplit(".", 1)[-1]
    tmp = tempfile.NamedTemporaryFile(delete=False, suffix=f".{ext}")
    tmp.close()

    state.update({"phase": "downloading", "progress": 0,
                  "message": "Downloading OpenJDK 21…"})

    def _hook(count, block, total):
        if total > 0:
            state["progress"] = min(int(count * block * 100 / total), 99)

    try:
        urllib.request.urlretrieve(url, tmp.name, _hook)
    except Exception as e:
        state.update({"phase": "error", "message": f"Download failed: {e}"})
        _safe_unlink(tmp.name)
        return

    state.update({"phase": "installing", "progress": 99,
                  "message": "Installing — follow any system prompts…"})
    try:
        if IS_WIN:
            subprocess.run(
                ["msiexec", "/i", tmp.name, "/passive", "/norestart"],
                check=True
            )
        elif IS_MAC:
            # .pkg — open the installer GUI (user must click through)
            subprocess.run(["open", tmp.name], check=True)
            time.sleep(45)   # give the user time to click through
        elif IS_LIN:
            import tarfile
            dest = os.path.expanduser("~/.local/jdk21")
            os.makedirs(dest, exist_ok=True)
            with tarfile.open(tmp.name, "r:gz") as tf:
                tf.extractall(dest)
            # find the bin/ directory and prepend to PATH
            for entry in os.listdir(dest):
                bp = os.path.join(dest, entry, "bin")
                if os.path.isdir(bp):
                    os.environ["PATH"] = bp + os.pathsep + os.environ["PATH"]
                    break
    except Exception as e:
        state.update({"phase": "error", "message": f"Install failed: {e}"})
        return
    finally:
        _safe_unlink(tmp.name)

    state["progress"] = 100
    if detect_java():
        state.update({"message": "Java installed successfully! Select your JAR."})
    else:
        state.update({"phase": "error",
                      "message": "Installed but 'java' not in PATH yet. "
                                 "Restart your terminal / reopen the launcher."})

def _safe_unlink(path: str):
    try:
        os.unlink(path)
    except Exception:
        pass

# ── Manifest + command builder ─────────────────────────────────────────────────
_manifest: dict = {}

def build_cmd(jar_path: str) -> list:
    """
    Build the java command from jar_path + optional manifest fields:
        jvm_args   : list[str]   extra JVM flags, e.g. ["-Xmx512m"]
        classpath  : list[str]   extra classpath entries
        main_class : str         explicit main class (skips -jar)
        args       : list[str]   program arguments appended at the end
    """
    mf  = _manifest
    cmd = [_java_binary()]
    for a in mf.get("jvm_args", []):
        cmd.append(str(a))
    cp = mf.get("classpath", [])
    if cp:
        cmd += ["-cp", os.pathsep.join([jar_path] + [str(c) for c in cp])]
    main = mf.get("main_class", "")
    if main:
        cmd.append(str(main))
    else:
        cmd += ["-jar", jar_path]
    for a in mf.get("args", []):
        cmd.append(str(a))
    return cmd

# ── Running process management ─────────────────────────────────────────────────
_proc:      subprocess.Popen | None = None
_proc_lock: threading.Lock          = threading.Lock()

def _stream_proc(proc: subprocess.Popen, label: str):
    """
    Drain stdout and stderr from a running process into the SSE buffer.
    Runs in a dedicated daemon thread.
    """
    def _drain(stream):
        try:
            for raw in stream:
                _push(raw.decode(errors="replace").rstrip())
        except Exception:
            pass

    t_out = threading.Thread(target=_drain, args=(proc.stdout,), daemon=True)
    t_err = threading.Thread(target=_drain, args=(proc.stderr,), daemon=True)
    t_out.start()
    t_err.start()
    t_out.join()
    t_err.join()
    proc.wait()
    rc = proc.returncode
    _push(f"\n[{label} — process exited with code {rc}]")
    state.update({"phase": "idle",
                  "message": f"{label} exited (code {rc})"})
    global _proc
    with _proc_lock:
        _proc = None

# ── HTTP IPC server ────────────────────────────────────────────────────────────
class Handler(http.server.BaseHTTPRequestHandler):

    def log_message(self, *_):
        pass   # silence the default access log

    # ── response helpers ───────────────────────────────────────────────────────
    def _cors(self):
        self.send_header("Access-Control-Allow-Origin",  f"http://127.0.0.1:{PORT}")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")

    def _json(self, data: dict, code: int = 200):
        body = json.dumps(data).encode()
        self.send_response(code)
        self._cors()
        self.send_header("Content-Type",   "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _html(self, html: str):
        body = html.encode("utf-8")
        self.send_response(200)
        self._cors()
        self.send_header("Content-Type",   "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    # ── OPTIONS pre-flight ─────────────────────────────────────────────────────
    def do_OPTIONS(self):
        self.send_response(204)
        self._cors()
        self.end_headers()

    # ── GET routes ─────────────────────────────────────────────────────────────
    def do_GET(self):
        path = self.path.split("?")[0]

        # ── serve index.html ──
        if path in ("/", ""):
            try:
                with open(INDEX, "r", encoding="utf-8") as f:
                    html = f.read()
                html = html.replace("__PYTHON_PORT__", str(PORT))
                self._html(html)
            except FileNotFoundError:
                self._json({"error": "index.html not found next to jar_launcher.py"}, 404)
            return

        if path == "/state":
            self._json(dict(state))
            return

        if path == "/pick_jar":
            p = pick("Select JAR file",
                     [("JAR files", "*.jar"), ("All files", "*.*")])
            self._json({"path": p})
            return

        if path == "/pick_manifest":
            p = pick("Select manifest.json",
                     [("JSON files", "*.json"), ("All files", "*.*")])
            result: dict = {"path": ""}
            if p and os.path.isfile(p):
                try:
                    with open(p, "r", encoding="utf-8") as f:
                        _manifest.clear()
                        _manifest.update(json.load(f))
                    result["path"] = p
                except Exception as e:
                    result["error"] = str(e)
            self._json(result)
            return

        if path == "/install":
            threading.Thread(target=install_java, daemon=True).start()
            self._json({"ok": True})
            return

        if path == "/kill":
            with _proc_lock:
                if _proc and _proc.poll() is None:
                    if IS_WIN:
                        # Windows: taskkill /T kills the whole process tree
                        subprocess.run(
                            ["taskkill", "/F", "/T", "/PID", str(_proc.pid)],
                            capture_output=True
                        )
                    else:
                        import signal as _sig
                        try:
                            os.killpg(os.getpgid(_proc.pid), _sig.SIGTERM)
                        except Exception:
                            _proc.terminate()
                    self._json({"ok": True})
                else:
                    self._json({"ok": False, "error": "No running process"})
            return

        if path == "/output":
            self._sse_stream()
            return

        self.send_response(404)
        self._cors()
        self.end_headers()

    # ── POST routes ────────────────────────────────────────────────────────────
    def do_POST(self):
        length = int(self.headers.get("Content-Length", "0") or 0)
        body   = self.rfile.read(length)
        path   = self.path.split("?")[0]

        if path == "/launch":
            global _proc
            try:
                data     = json.loads(body) if body else {}
                jar_path = data.get("jar", "").strip()

                if not jar_path or not os.path.isfile(jar_path):
                    self._json({"ok": False, "error": "JAR file not found on disk"})
                    return

                with _proc_lock:
                    if _proc and _proc.poll() is None:
                        self._json({"ok": False,
                                    "error": "A JAR is already running — kill it first"})
                        return

                    # clear previous output
                    with _out_lock:
                        _out_lines.clear()

                    cmd      = build_cmd(jar_path)
                    cwd      = os.path.dirname(jar_path) or HERE
                    label    = os.path.basename(jar_path)

                    _push("[Launching] " + " ".join(shlex.quote(c) for c in cmd))
                    _push("")

                    # Platform-specific Popen flags
                    kwargs: dict = dict(
                        cwd    = cwd,
                        stdout = subprocess.PIPE,
                        stderr = subprocess.PIPE,
                    )
                    if IS_WIN:
                        # Don't open a separate console window on Windows
                        kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW
                    elif IS_LIN or IS_MAC:
                        # Start in its own process group so we can kill the tree
                        kwargs["start_new_session"] = True

                    _proc = subprocess.Popen(cmd, **kwargs)

                state.update({
                    "phase":   "running",
                    "message": f"Running {label}",
                })
                threading.Thread(
                    target=_stream_proc,
                    args=(_proc, label),
                    daemon=True
                ).start()
                self._json({"ok": True})

            except Exception as e:
                state.update({"phase": "error", "message": str(e)})
                self._json({"ok": False, "error": str(e)})
            return

        self.send_response(404)
        self._cors()
        self.end_headers()

    # ── Server-Sent Events ─────────────────────────────────────────────────────
    def _sse_stream(self):
        """
        Keeps an open HTTP connection and pushes new output lines as SSE events.
        Each line is JSON-encoded so the JS side can JSON.parse(e.data) safely.
        A ': ping' comment is sent every ~15 s to keep the connection alive through
        proxies and browser idle timers.
        """
        self.send_response(200)
        self._cors()
        self.send_header("Content-Type",      "text/event-stream")
        self.send_header("Cache-Control",     "no-cache")
        self.send_header("X-Accel-Buffering", "no")     # disable nginx buffering
        self.end_headers()

        waiter = threading.Event()
        sent   = 0

        with _out_lock:
            _out_waiters.append(waiter)

        try:
            while True:
                waiter.wait(timeout=15)
                waiter.clear()

                with _out_lock:
                    batch = _out_lines[sent:]
                    sent += len(batch)

                for line in batch:
                    msg = f"data: {json.dumps(line)}\n\n".encode()
                    try:
                        self.wfile.write(msg)
                        self.wfile.flush()
                    except (BrokenPipeError, ConnectionResetError, OSError):
                        return

                # heartbeat
                try:
                    self.wfile.write(b": ping\n\n")
                    self.wfile.flush()
                except (BrokenPipeError, ConnectionResetError, OSError):
                    return
        finally:
            with _out_lock:
                try:
                    _out_waiters.remove(waiter)
                except ValueError:
                    pass


# ── Server bootstrap ───────────────────────────────────────────────────────────
def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]

PORT: int = _free_port()

class _ThreadedServer(socketserver.ThreadingMixIn, socketserver.TCPServer):
    """Each request in its own thread — required so SSE doesn't block API calls."""
    allow_reuse_address = True
    daemon_threads      = True

def _wait_ready(timeout: float = 6.0) -> bool:
    """Poll until the server socket accepts connections."""
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            with socket.create_connection(("127.0.0.1", PORT), timeout=0.2):
                return True
        except OSError:
            time.sleep(0.05)
    return False


# ── Entry point ────────────────────────────────────────────────────────────────
if __name__ == "__main__":
    if not os.path.isfile(INDEX):
        sys.exit(
            f"\n  ERROR: index.html not found at:\n    {INDEX}\n\n"
            "  Place index.html in the same folder as jar_launcher.py and try again.\n"
        )

    print(f"\n  ☕  JAR Launcher  —  starting up…")

    # Detect Java in the background so the UI doesn't block
    threading.Thread(target=detect_java, daemon=True).start()

    # Start the HTTP server in a background thread
    _srv = _ThreadedServer(("127.0.0.1", PORT), Handler)
    threading.Thread(target=_srv.serve_forever, daemon=True).start()

    # Wait until the server socket is ready before opening the browser
    if _wait_ready():
        url = f"http://127.0.0.1:{PORT}/"
        print(f"  Listening on {url}")
        print(f"  Opening browser…")
        print(f"  Press Ctrl+C to quit.\n")
        webbrowser.open(url)
    else:
        print(f"  WARNING: server took too long to start.")
        print(f"  Open http://127.0.0.1:{PORT}/ manually.\n")

    # ── MAIN THREAD: drain the tkinter picker queue ───────────────────────────
    # tkinter dialogs must run on the main thread (strict requirement on macOS,
    # safer everywhere). The HTTP handler threads push work here and block until
    # the main thread signals done.
    try:
        while True:
            try:
                title, filetypes, box, done = _pick_q.get(timeout=1)
            except queue.Empty:
                continue
            box["path"] = _pick_main(title, filetypes)
            done.set()
    except KeyboardInterrupt:
        print("\n  Shutting down…")
        _srv.shutdown()
        print("  Bye!\n")

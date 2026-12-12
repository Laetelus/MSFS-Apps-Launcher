"""Config editor GUI for the MSFS app launcher.

    pip install pywebview pystray pillow
    python gui.py [--config path\to\apps.json]

The window is an HTML page (ui/index.html) talking to the Api class below.
It edits the same apps.json the launcher reads; changes apply the next time
the sim starts.

"""
import argparse
import ctypes
import json
import logging
import os
import re
import socket
import subprocess
import sys
import threading
import time
from logging.handlers import RotatingFileHandler
from pathlib import Path

import webview

try:
    from PIL import Image, ImageDraw
    import pystray
    HAS_SYSTRAY = True
except ImportError:
    HAS_SYSTRAY = False

import config
import diag
import exe_xml

log = logging.getLogger("launcher")


# Setup logging if not already configured
if not log.handlers:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s  %(message)s",
    )

log.info("System tray support available: %s", HAS_SYSTRAY)

BASE = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent))
if getattr(sys, "frozen", False):
    HERE = Path(sys.executable).resolve().parent
    UI_DIR = BASE / "ui"          # bundled data lives next to the exe (or in _internal)
else:
    HERE = Path(__file__).resolve().parent.parent  # running as a script (src/), go up to root
    UI_DIR = HERE / "ui"

GUI_LOCK_FILE = HERE / ".gui_running"
GUI_PORT = config.GUI_PORT  # Port used for GUI singleton detection

NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


SHOW_MESSAGE = b"show"
QUIT_MESSAGE = b"quit"
LAUNCH_APPEAR_SECONDS = 30    # after Start MSFS, give up if the sim process never appears
WINDOW_BG = "#0a1628"          # matches --bg in ui/style.css (shown before the page paints)
NOTIFY_DELAY_SECONDS = 5       # tray toast waits this long so it doesn't collide with other apps' toasts
SHOW_FALLBACK_SECONDS = 8     # show the window even if the page never reports "loaded"
LOG_LINE = re.compile(r"^(\d{4}-\d{2}-\d{2}) (\d{2}:\d{2}:\d{2},\d+)\s+(.*)$")
LOG_TAIL_BYTES = 64 * 1024   # only the end of launcher.log is ever read


def create_gui_lock_socket():
    """Create a socket listener to indicate this GUI instance is running.
    Returns the socket if successful, None if another instance is already running."""
    try:
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        # Exclusive: on Windows SO_REUSEADDR would let a second instance bind the same port
        if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        sock.bind(('127.0.0.1', GUI_PORT))
        sock.listen(5)
        log.info("GUI lock socket created on port %d", GUI_PORT)
        return sock
    except OSError as e:
        if getattr(e, "winerror", None) == 10013:
            log.error("Port %d is reserved or blocked by Windows (WinError 10013), "
                      "not by another GUI: %s", GUI_PORT, e)
        else:
            log.info("GUI lock socket in use (another instance is running): %s", e)
        return None


def signal_running_instance():
    """Ask the GUI that is already running to show its window. True if it answered."""
    try:
        # Let the running instance take focus (we were just launched, so we may grant it)
        ctypes.windll.user32.AllowSetForegroundWindow(-1)   # ASFW_ANY
    except Exception:
        pass
    try:
        with socket.create_connection(('127.0.0.1', GUI_PORT), timeout=2) as sock:
            sock.sendall(SHOW_MESSAGE)
        return True
    except OSError as e:
        log.error("Could not reach the running GUI: %s", e)
        return False


def listen_for_show(lock_socket, on_show, on_quit=None):
    """Background thread: a second launch connects and sends "show".
    (launcher.py also connects, sending nothing, just to see if we are running.)"""
    while True:
        try:
            conn, _ = lock_socket.accept()
        except OSError:
            return   # socket closed: the app is exiting
        try:
            conn.settimeout(1)
            msg = conn.recv(16).strip()
            if msg == SHOW_MESSAGE:
                log.info("Another launch asked to show the GUI")
                on_show()
            elif msg == QUIT_MESSAGE and on_quit:
                # Lets a script restart the GUI even when it runs elevated (diagnostics)
                log.info("Asked to quit over the lock socket")
                on_quit()
        except OSError:
            pass
        finally:
            conn.close()


def is_running(exe_name):
    """True if a process with this image name is running."""
    try:
        out = subprocess.run(
            ["tasklist", "/FI", f"IMAGENAME eq {exe_name}", "/FO", "CSV", "/NH"],
            capture_output=True, text=True, creationflags=NO_WINDOW, timeout=5
        ).stdout
        return out.lstrip().startswith('"')
    except Exception:
        return False


class ActivityLogHandler(logging.Handler):
    """Append a record to launcher.log (the file the Activity Log panel shows).
    Opens and closes the file per line, so the launcher can still rotate it."""

    def __init__(self, path):
        super().__init__(logging.INFO)
        self.path = Path(path)
        self.setFormatter(logging.Formatter("%(asctime)s  %(message)s"))

    def emit(self, record):
        try:
            with open(self.path, "a", encoding="utf-8") as f:
                f.write(self.format(record) + "\n")
        except Exception:
            pass   # the log panel is a convenience; never fail an action over it


# Messages meant for the Activity Log panel (also printed like every other GUI message)
activity = logging.getLogger("launcher.activity")


def create_tray_icon():
    """The tray icon: the same artwork as the exe / taskbar icon (generate_icon.py)."""
    if not HAS_SYSTRAY:
        return None
    try:
        import generate_icon
        img = generate_icon.render(64)
        log.info("Tray icon image created successfully")
        return img
    except Exception as e:
        log.error("Failed to create tray icon image: %s", e)
        return None


def use_own_taskbar_identity():
    """Give the process its own taskbar identity. Without this, running from source
    groups the window under python.exe and shows Python's icon on the taskbar."""
    try:
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("MSFSAppLauncher.GUI")
    except Exception:
        pass


class Api:
    """Methods here are callable from the page as pywebview.api.<name>()."""

    def __init__(self, path, sim_exe="FlightSimulator.exe"):
        self._path = Path(path)
        self._window = None   # underscore: not exposed to the page
        self._cfg = None
        self._sim_exe = sim_exe
        self._monitor_thread = None
        self._running = True
        self._tray_icon = None
        self._sim_running = False
        self._window_visible = False   # False while hidden in the tray
        self._tray_ready = threading.Event()   # set once the tray icon is visible
        self._quitting = False   # True when the app is really exiting (not just hiding to tray)
        self._log_cache = (None, [])   # ((mtime, size), parsed entries) of launcher.log
        self._watch_changed = threading.Event()   # set when the page switches games
        self._wake = threading.Event()            # wakes the monitor early
        self._launch_deadline = None   # set while a GUI start waits for the sim process
        self._startup_shown = threading.Event()   # the first show (after page load) is done
        self._show_requested = False   # a second launch asked to show during startup
        self._startup_lock = threading.Lock()   # guards the two fields above
        self._diag = None          # diag.WebViewDiag: blank-window hunt (see diag.py)
        self._lock_socket = None   # single-instance socket (closed before a self-restart)

    def _setting(self, key, default=None):
        """Read one GUI setting (the page and this object share the same config)."""
        try:
            if not self._cfg:
                self._cfg = config.load(self._path)
            return self._cfg.get("settings", {}).get(key, default)
        except Exception:
            return default

    def get_config(self):
        """Load full config with all profiles."""
        self._cfg = config.load(self._path)
        return self._cfg

    def config_path(self):
        return str(self._path)

    def save_config(self, cfg):
        """Save the updated config."""
        try:
            self._cfg = cfg
            config.save(self._path, cfg)
            return {"ok": True}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def get_settings(self):
        """Get current GUI settings."""
        if not self._cfg:
            self._cfg = config.load(self._path)
        return self._cfg.get("settings", {})

    def save_settings(self, settings):
        """Save GUI settings."""
        try:
            if not self._cfg:
                self._cfg = config.load(self._path)
            self._cfg["settings"] = settings
            config.save(self._path, self._cfg)
            log.info("Settings saved: %s", settings)
            return {"ok": True}
        except Exception as exc:
            log.error("Error saving settings: %s", exc)
            return {"ok": False, "error": str(exc)}

    # ---- exe.xml integration (the page only ever passes an install id, never a path) ----

    @staticmethod
    def _describe(install):
        return {"id": install["id"], "sim": install["sim"], "store": install["store"],
                **exe_xml.inspect(install["folder"])}

    @staticmethod
    def _find_install(install_id):
        for install in exe_xml.installs():
            if install["id"] == install_id:
                return install
        raise exe_xml.ExeXmlError("That MSFS installation was not found.")

    def exe_xml_status(self):
        """State of exe.xml for every MSFS installation found on this PC."""
        return [self._describe(i) for i in exe_xml.installs()]

    def _exe_xml_change(self, install_id, change):
        try:
            install = self._find_install(install_id)
        except exe_xml.ExeXmlError as exc:
            return {"ok": False, "error": str(exc), "status": None}
        try:
            result = change(install["folder"])
            log.info("exe.xml (%s): %s%s", install_id, result["message"],
                     f" backup: {result['backup']}" if result["backup"] else "")
            return {"ok": True, **result, "status": self._describe(install)}
        except exe_xml.ExeXmlError as exc:
            log.error("exe.xml (%s) failed: %s", install_id, exc)
            return {"ok": False, "error": str(exc), "status": self._describe(install)}
        except Exception as exc:   # never let the page see a crash
            log.exception("exe.xml (%s) unexpected error", install_id)
            return {"ok": False, "error": f"Unexpected error: {exc}", "status": self._describe(install)}

    def exe_xml_add(self, install_id):
        return self._exe_xml_change(install_id, exe_xml.add)

    def exe_xml_remove(self, install_id):
        return self._exe_xml_change(install_id, exe_xml.remove)

    def exe_xml_open_folder(self, install_id):
        try:
            exe_xml.open_folder(self._find_install(install_id)["folder"])
            return {"ok": True}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def browse_exe(self, folder=None):
        kwargs = {"file_types": ("Programs (*.exe)",)}
        if folder and Path(folder).is_dir():
            kwargs["directory"] = folder
        result = self._window.create_file_dialog(webview.FileDialog.OPEN, **kwargs)
        return result[0] if result else None

    def check_path_exists(self, path):
        """Check if a file path exists."""
        if not path:
            return False
        return Path(path).exists()

    def open_app_folder(self, path):
        """Open the app's folder in Explorer (the nearest folder that still exists, when
        the app was moved or uninstalled). The exe is selected if it is still there."""
        if not path:
            return {"ok": False, "error": "No path set for this app."}
        try:
            p = Path(path)
            if p.is_file():
                # One string, quotes only around the path: Explorer misreads the
                # list form ("/select,E:\My Folder\x.exe" quoted as a whole) when
                # the path has spaces and opens a default folder instead.
                subprocess.Popen(f'explorer /select,"{p}"')
                return {"ok": True, "opened": str(p.parent)}
            folder = p.parent
            while not folder.is_dir():
                if folder == folder.parent:
                    return {"ok": False, "error": "None of that folder exists anymore."}
                folder = folder.parent
            os.startfile(str(folder))
            return {"ok": True, "opened": str(folder), "exact": folder == p.parent}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def diag_ping(self, info):
        """The page's watchdog report every 2 s (see diag.py)."""
        if self._diag:
            self._diag.page_report(info)
        return True

    def get_launcher_logs(self, lines=50):
        """Recent entries from launcher.log as [{date, time, msg}], oldest first.

        The page polls this every second, so the file is only re-read when its
        size or modified time changes, and only its last LOG_TAIL_BYTES are read.
        Lines without a timestamp (e.g. traceback lines) belong to the entry above.
        """
        if self._diag:
            self._diag.heartbeat()   # the page is alive and polling
        log_file = self._path.parent / "launcher.log"
        try:
            st = log_file.stat()
        except OSError:
            return []
        key = (st.st_mtime_ns, st.st_size)
        if self._log_cache[0] == key:
            return self._log_cache[1][-lines:]

        try:
            with open(log_file, "rb") as f:
                start = max(0, st.st_size - LOG_TAIL_BYTES)
                f.seek(start)
                text = f.read().decode("utf-8", errors="replace")
            raw = text.splitlines()
            if start > 0 and raw:
                raw = raw[1:]   # first line was probably cut in half by the seek

            logs = []
            for line in raw:
                if not line.strip():
                    continue
                m = LOG_LINE.match(line)
                if m:
                    logs.append({"date": m[1], "time": m[2], "msg": m[3]})
                elif logs:
                    logs[-1]["msg"] += "\n" + line   # continuation of the previous entry
                # else: continuation whose entry was cut off by the tail; skip it

            self._log_cache = (key, logs)
            return logs[-lines:]
        except Exception as e:
            return [{"date": "N/A", "time": "ERROR", "msg": str(e)}]

    def is_msfs_running(self):
        """Check if MSFS is currently running."""
        return is_running(self._sim_exe)

    # ---- sim status + Start button (the page passes the game exe, never a path) ----

    def sim_state(self):
        """What the header shows: is the watched sim running / starting, can we start it?"""
        install = exe_xml.install_for_exe(self._sim_exe)
        return {**self._sim_status(),
                "launchable": install is not None,
                "store": install["store"] if install else None}

    def _sim_status(self):
        return {"exe": self._sim_exe,
                "running": bool(self._sim_running),
                "starting": self._launch_deadline is not None}

    def watch_game(self, exe_name):
        """The page switched games: watch that exe from now on. Returns the new state."""
        exe_name = (exe_name or "").strip()
        if exe_name and exe_name.lower() != self._sim_exe.lower():
            log.info("Now watching %s", exe_name)
            self._sim_exe = exe_name
            self._sim_running = is_running(exe_name)
            self._launch_deadline = None   # a start of the other game doesn't apply here
            self._watch_changed.set()      # monitor restarts its "previous state" (no false exit)
            self._wake.set()
        return self.sim_state()

    def launch_sim(self):
        """Start the watched sim via its Store app or Steam."""
        if is_running(self._sim_exe):
            return {"ok": False, "error": "The sim is already running."}
        install = exe_xml.install_for_exe(self._sim_exe)
        if not install:
            return {"ok": False, "error": f"No MSFS installation found that runs {self._sim_exe}."}
        try:
            exe_xml.start_sim(install)
        except exe_xml.ExeXmlError as exc:
            log.error("%s", exc)
            return {"ok": False, "error": str(exc)}
        activity.info("Starting %s from the GUI (%s)", install["sim"], install["store"])
        # "Starting" until the process shows up; the monitor checks faster meanwhile
        self._launch_deadline = time.time() + LAUNCH_APPEAR_SECONDS
        self._wake.set()
        return {"ok": True, **self._sim_status()}

    def _push_sim_state(self, **extra):
        """Tell the page the sim state changed (no polling from the page)."""
        if not self._window:
            return
        try:
            state = json.dumps({**self._sim_status(), **extra})
            self._window.evaluate_js(f"window.onSimState && window.onSimState({state})")
        except Exception:
            pass   # page not loaded yet; it asks for sim_state() itself when ready

    def _monitor_msfs(self):
        """Background thread: monitor MSFS and optionally close GUI if it stops."""
        prev_running = None
        while self._running:
            if self._watch_changed.is_set():   # a different game is watched now
                self._watch_changed.clear()
                prev_running = None
            sim_running = is_running(self._sim_exe)

            # A start from the GUI: done once the process appears, given up after a while
            launch_timed_out = False
            if self._launch_deadline is not None:
                if sim_running:
                    self._launch_deadline = None
                elif time.time() > self._launch_deadline:
                    self._launch_deadline = None
                    launch_timed_out = True
                    activity.info("%s did not start within %ss", self._sim_exe, LAUNCH_APPEAR_SECONDS)

            if sim_running != prev_running or launch_timed_out:
                self._sim_running = sim_running
                self._push_sim_state(timedOut=launch_timed_out)
                if not sim_running and prev_running:  # MSFS just stopped
                    log.info("MSFS stopped")
                    if self._setting("closeWithMSFS", False):
                        if self._window_visible:
                            # The user has the window open: never close it under them
                            log.info("MSFS exited; GUI is open, keeping it")
                        else:
                            log.info("Closing GUI because MSFS exited")
                            self._close_app()
                            return
                elif sim_running and not prev_running:  # MSFS just started
                    log.info("MSFS started")
                prev_running = sim_running

            # Check every 2 s; every 0.5 s while starting, so a quick start-then-close is seen.
            # Wakes early when the page switches games or presses Start.
            self._wake.wait(0.5 if self._launch_deadline is not None else 2)
            self._wake.clear()

    def _notify(self, message):
        """Windows toast from the tray icon (no-op without a tray). Waits (off the
        calling thread) until the icon is actually in the tray; never takes focus."""
        if not self._tray_icon:
            return

        def send():
            if not self._tray_ready.wait(10):
                log.warning("Tray icon not ready; skipped notification")
                return
            # Other apps (e.g. TouchdownGrader) toast at the same moment when they start
            # with the sim, and Windows drops overlapping balloons. Let theirs go first.
            time.sleep(NOTIFY_DELAY_SECONDS)
            try:
                self._tray_icon.notify(message, "MSFS App Launcher")
            except Exception as e:
                log.warning("Tray notification failed: %s", e)
        threading.Thread(target=send, daemon=True).start()

    def _close_app(self):
        """Really exit the application (bypasses hide-to-tray)."""
        self._quitting = True
        self._running = False
        if self._tray_icon:
            try:
                self._tray_icon.stop()
            except Exception:
                pass
        if self._window:
            self._window.destroy()

    def _center_window(self):
        """Move the window to the middle of the screen it is on (primary as fallback)."""
        w = self._window
        screens = webview.screens or []
        if not screens:
            return
        primary = next((s for s in screens if s.x == 0 and s.y == 0), screens[0])
        screen = next((s for s in screens
                       if s.x <= w.x < s.x + s.width and s.y <= w.y < s.y + s.height),
                      primary)
        x = screen.x + max(0, (screen.width - w.width) // 2)
        y = screen.y + max(0, (screen.height - w.height) // 2)
        w.move(x, y)

    def _show_window(self, center=False):
        """Bring the window back from the tray / taskbar, optionally centered."""
        if not self._window:
            return
        try:
            self._window.show()
            self._window_visible = True
            try:
                self._window.restore()   # in case it was minimized
            except Exception:
                pass
            if center:
                self._center_window()
            log.info("GUI shown%s", " (centered)" if center else "")
            self._nudge_repaint()
            if self._diag:
                self._diag.check_later("show")   # did it really paint? (diag.py)
        except Exception as e:
            log.error("Error showing window: %s", e)

    def _nudge_repaint(self):
        """Resize by 1 px and back, shortly after showing. Makes WebView2 rebuild its
        surface; works around the rare black/blank window after a hide/show."""
        def nudge():
            try:
                w, h = self._window.width, self._window.height
                self._window.resize(w + 1, h)
                self._window.resize(w, h)
            except Exception as e:
                log.debug("Repaint nudge failed: %s", e)
        t = threading.Timer(0.3, nudge)
        t.daemon = True
        t.start()

    def _request_show(self):
        """A second launch asked us to show. During startup (page not shown yet), wait
        for it instead of showing a window WebView2 hasn't painted into."""
        with self._startup_lock:
            if not self._startup_shown.is_set():
                self._show_requested = True
                log.info("Show requested during startup; showing once the page is ready")
                return
        self._show_window(center=True)

    def start_monitor(self):
        """Start MSFS monitoring thread."""
        if not self._monitor_thread or not self._monitor_thread.is_alive():
            self._monitor_thread = threading.Thread(target=self._monitor_msfs, daemon=True)
            self._monitor_thread.start()

    def _setup_tray_icon(self):
        """Setup system tray icon with menu."""
        if not HAS_SYSTRAY or self._tray_icon:
            log.info("Tray icon setup skipped (systray: %s, already_created: %s)", HAS_SYSTRAY, self._tray_icon is not None)
            return

        log.info("Creating tray icon image...")
        icon_image = create_tray_icon()
        if not icon_image:
            log.error("Failed to create tray icon image")
            return

        def show_window(icon=None, item=None):
            """Show window from tray menu."""
            self._show_window()

        def quit_app(icon=None, item=None):
            """Quit app from tray menu."""
            log.info("Quit selected from tray menu")
            self._running = False
            self._quitting = True
            try:
                if icon:
                    icon.stop()
            except Exception as e:
                log.error("Error stopping icon: %s", e)
            try:
                if self._window:
                    self._window.destroy()
            except Exception as e:
                log.error("Error destroying window: %s", e)

        # Create menu with Show as default (will be triggered on left-click)
        menu = pystray.Menu(
            pystray.MenuItem("Show", show_window, default=True),
            pystray.MenuItem("Quit", quit_app),
        )

        try:
            self._tray_icon = pystray.Icon(
                "msfs_launcher",
                icon_image,
                "MSFS App Launcher",
                menu=menu
            )
            
            log.info("Tray icon created, starting in background thread...")
            # Run tray icon in background thread
            def tray_ready(icon):
                icon.visible = True
                self._tray_ready.set()
            tray_thread = threading.Thread(
                target=lambda: self._tray_icon.run(setup=tray_ready), daemon=True)
            tray_thread.start()
            log.info("Tray icon thread started successfully")
        except Exception as e:
            log.error("Failed to setup tray icon: %s", e)
            self._tray_icon = None


def _stress_from_file(flag):
    """diag_stress.txt next to apps.json holding a number N: run the stress test even when
    exe.xml starts the GUI (no way to pass --stress there). 0 or no file: off."""
    try:
        return max(0, int(flag.read_text().strip() or 0))
    except Exception:
        return 0


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--config", help="path to apps.json")
    parser.add_argument("--sim", help="override sim executable name")
    parser.add_argument("--minimized", action="store_true", help="start hidden (tray) or minimized")
    parser.add_argument("--stress", type=int, default=0, metavar="N",
                        help="diagnostics: hide/show the window N times by itself (blank-window hunt)")
    parser.add_argument("--no-gpu", action="store_true",
                        help="diagnostics: run WebView2 without GPU acceleration")
    args = parser.parse_args()
    path = Path(args.config) if args.config else HERE / "apps.json"

    # The GUI's own log (incl. pywebview / WebView2 errors), kept next to launcher.log.
    # Without it, messages are lost whenever the GUI runs without a console.
    gui_log = RotatingFileHandler(path.parent / "gui.log", maxBytes=500_000, backupCount=1,
                                  encoding="utf-8")
    gui_log.setFormatter(logging.Formatter("%(asctime)s  %(levelname)-7s %(name)s: %(message)s"))
    logging.getLogger().addHandler(gui_log)
    log.info("GUI starting (pid %s): %s", os.getpid(), " ".join(sys.argv[1:]) or "no arguments")

    # Without --sim, watch the game that was last selected in the GUI
    sim_exe = args.sim
    if not sim_exe:
        try:
            sim_exe = config.load(path).get("lastGame") or "FlightSimulator.exe"
        except Exception:
            sim_exe = "FlightSimulator.exe"

    # Only one GUI at a time: if one is already running, bring it forward and exit
    lock_socket = create_gui_lock_socket()
    if not lock_socket:
        if signal_running_instance():
            log.info("GUI already running; asked it to show its window. Exiting.")
        else:
            log.error("Port %d is in use but the running GUI did not answer. Exiting.", GUI_PORT)
        return

    api = Api(path, sim_exe=sim_exe)
    api._lock_socket = lock_socket

    # WebView2 data in a fixed folder (not a temp folder deleted on exit), so its crash
    # dumps (webview_data/EBWebView/Crashpad/reports) survive for diagnosis.
    webview_data = path.parent / "webview_data"
    restart_args = ["--config", str(path)] + (["--sim", args.sim] if args.sim else [])
    api._diag = diag.WebViewDiag(api, webview_data, UI_DIR / "index.html", restart_args)
    if args.no_gpu:
        os.environ["WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS"] = "--disable-gpu"
        log.info("diag: GPU acceleration disabled for WebView2 (--no-gpu)")
    activity.addHandler(ActivityLogHandler(path.parent / "launcher.log"))
    use_own_taskbar_identity()

    # Create the window hidden: it is only shown (centered) once the page has rendered,
    # so you never see the blank/black frame WebView2 paints while it starts up.
    api._window = webview.create_window(
        "MSFS App Launcher", str(UI_DIR / "index.html"),
        js_api=api, width=1160, height=720, min_size=(1160, 720),
        hidden=True, background_color=WINDOW_BG)

    # Setup tray icon first (if available)
    if HAS_SYSTRAY:
        api._setup_tray_icon()

    first_show = threading.Lock()
    shown = []
    page_loaded = threading.Event()
    started_at = time.time()

    def on_page_loaded():
        if not page_loaded.is_set():
            log.info("Page loaded after %.1fs", time.time() - started_at)
        page_loaded.set()
        api._diag.attach()
        api._diag.start_watchdog()
        show_first_time()

    def on_load_timeout():
        """The page hasn't loaded yet: reload it once, then show the window anyway."""
        if not page_loaded.is_set():
            log.warning("Page did not load within %ss; reloading it", SHOW_FALLBACK_SECONDS)
            try:
                api._window.load_url(str(UI_DIR / "index.html"))
            except Exception as e:
                log.error("Reloading the page failed: %s", e)

            def check_again():
                if not page_loaded.is_set():
                    log.error("Page still not loaded %ss after the reload (WebView2 did not start). "
                              "Close the GUI and start it again.", SHOW_FALLBACK_SECONDS)
            later = threading.Timer(SHOW_FALLBACK_SECONDS, check_again)
            later.daemon = True
            later.start()
        show_first_time()

    def show_first_time():
        """Runs once: when the page has loaded, or after a timeout as a fallback."""
        with first_show:
            if shown:
                return
            shown.append(True)
        with api._startup_lock:   # from here on, show requests are handled directly
            api._startup_shown.set()
            show_requested = api._show_requested
        try:
            # A second launch during startup means "show me", even if started minimized
            if not args.minimized or show_requested:
                api._show_window(center=True)
            elif api._tray_icon:
                log.info("GUI started hidden in system tray")
                api._notify("Running MSFS Apps Launcher in the system tray.")
            else:
                api._show_window(center=True)
                api._window.minimize()
                log.info("GUI started minimized to taskbar")
        except Exception as e:
            log.error("Error showing the window at startup: %s", e)
        stress = args.stress or _stress_from_file(path.parent / "diag_stress.txt")
        if stress:
            api._diag.stress(stress)

    api._window.events.loaded += on_page_loaded
    # Fallback in case the page never reports "loaded" (it should within a second or two)
    fallback = threading.Timer(SHOW_FALLBACK_SECONDS, on_load_timeout)
    fallback.daemon = True
    fallback.start()

    # Setup event handlers
    def on_minimized(window):
        """Minimize button: hide to tray or stay on the taskbar, per settings."""
        if api._tray_icon and api._setting("minimizeButtonAction", "tray") == "tray":
            window.hide()
            api._window_visible = False
            api._diag._check_seq += 1   # cancel a pending health check for the last show
            log.info("GUI minimized to system tray")
        # "taskbar": the window is already minimized, nothing more to do

    def on_closing():
        """Close button: hide to tray or exit, per settings."""
        if (not api._quitting and api._tray_icon
                and api._setting("closeButtonAction", "tray") == "tray"):
            api._window.hide()
            api._window_visible = False
            log.info("GUI hidden to system tray (close button)")
            return False   # cancel the close, keep running in the tray
        api._running = False
        if api._tray_icon:
            try:
                api._tray_icon.stop()
            except Exception:
                pass
        # Close lock socket
        try:
            lock_socket.close()
            log.info("GUI lock socket closed")
        except Exception as e:
            log.error("Error closing lock socket: %s", e)
        return True
    
    api._window.events.closing += on_closing
    api._window.events.minimized += on_minimized

    # A second launch of the GUI shows (and centers) this window instead of opening another
    threading.Thread(target=listen_for_show,
                     args=(lock_socket, api._request_show, api._close_app),
                     daemon=True).start()

    # Start MSFS monitoring (doesn't block GUI, just monitors)
    api.start_monitor()

    # Run the window
    # Window + taskbar icon. The packaged exe already carries it; from source, use the file.
    icon = HERE / "assets" / "launcher.ico"
    webview.start(icon=str(icon) if not getattr(sys, "frozen", False) and icon.exists() else None,
                  private_mode=False, storage_path=str(webview_data))


if __name__ == "__main__":
    main()

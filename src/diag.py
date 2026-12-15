"""WebView2 diagnostics for the blank-window bug.

Symptom (Dec 2026): after hiding to the tray and showing again while MSFS is loading,
the window sometimes shows only its navy background (#0a1628) and no page. The normal
log can't explain it, because Python is never told when WebView2 dies or stops painting.

This module adds what is needed to find the real cause, and a recovery:
  * logs WebView2 process failures (renderer / GPU / browser) with kind, reason, exit code
  * logs window-handle re-creation and WebView2 control visibility changes
  * after every show: checks that the page is alive (heartbeat) and actually painted
    (screenshot of the window), saves a screenshot of a blank window into diag/
  * recovery ladder: repaint nudge -> reload page -> restart the GUI
  * --stress N: hides and shows the window N times by itself to try to reproduce the bug

Every line it writes to gui.log starts with "diag:" so it is easy to grep.
"""
import ctypes
import logging
import random
import subprocess
import sys
import threading
import time
from ctypes import wintypes
from pathlib import Path

log = logging.getLogger("launcher.diag")

BG_RGB = (0x0a, 0x16, 0x28)      # WINDOW_BG / --bg: what a blank window shows
BLANK_TOLERANCE = 8              # per channel
BLANK_FRACTION = 0.985           # this share of background pixels = blank
TITLE_BAR_PX = 45                # skip the title bar when sampling
HEARTBEAT_STALE_SECONDS = 6      # page polls get_launcher_logs every 1 s while visible
CHECK_DELAY_SECONDS = 2.5        # after a show, give WebView2 time to paint
UI_CALL_TIMEOUT = 4              # UI thread not answering within this = hung
WATCHDOG_SECONDS = 5             # light check while the window is open (CPU only)
FRAME_STALE_MS = 5000            # visible page without a frame for this long = stuck
PING_STALE_SECONDS = 8           # page reports every 2 s


class WebViewDiag:
    def __init__(self, api, data_dir, index_path, restart_args):
        self.api = api
        self.index_path = str(index_path)
        self.data_dir = Path(data_dir)
        self.diag_dir = self.data_dir.parent / "diag"
        self.restart_args = restart_args
        self.last_page_call = 0.0
        self.attached = False
        self.failed_kind = None          # last ProcessFailedKind seen
        self._handlers = []              # keep .NET delegates alive
        self._check_lock = threading.Lock()
        self._check_seq = 0
        self.stress_running = False
        self.page = {}                   # last diag_ping report from the page
        self.page_at = 0.0
        self._watchdog = None

    # ---------- plumbing ----------
    def heartbeat(self):
        """Called from every page -> Python poll (the page is alive and its JS runs)."""
        self.last_page_call = time.time()

    def page_report(self, info):
        self.page = info or {}
        self.page_at = time.time()

    # ---------- watchdog while the window is open ----------
    def start_watchdog(self):
        """Every 5 s while the window is open: engine alive? page answering? frames
        running? All CPU-only (no screen capture, no GPU work). Only when one of these
        fails does it run the full check (with a one-off pixel capture) and recover."""
        if self._watchdog:
            return
        self._watchdog = threading.Thread(target=self._watch, daemon=True)
        self._watchdog.start()
        log.info("diag: watchdog started (every %ss while the window is open)", WATCHDOG_SECONDS)

    def _watch(self):
        while self.api._running:
            time.sleep(WATCHDOG_SECONDS)
            if not self.api._window_visible or self.stress_running:
                continue
            try:
                t0 = time.perf_counter()
                problem = self._light_check()
                ms = (time.perf_counter() - t0) * 1000
                if ms > 50:
                    log.info("diag: watchdog check took %.0f ms", ms)
                if problem:
                    log.warning("diag: watchdog: %s; running full check", problem)
                    self.check_later("watchdog: " + problem, delay=0.1)
                    time.sleep(15)   # let the check / recovery finish
            except Exception as e:  # noqa: BLE001
                log.error("diag: watchdog error %r", e)

    def _light_check(self):
        """Returns a short description of what looks wrong, or None."""
        try:
            st = self.ui(_ui_state)
        except TimeoutError:
            return "UI thread not answering"
        if st.get("state") == "Minimized" or st.get("formVisible") is False:
            return None
        if st.get("core") is False:
            return "WebView2 engine gone"
        now = time.time()
        p = self.page
        if self.page_at and not p.get("visible", True):
            # Hidden or covered (e.g. by MSFS): the browser throttles the page's timers
            # (down to once a minute), so silence means nothing here.
            return None
        if self.last_page_call and now - self.last_page_call > HEARTBEAT_STALE_SECONDS:
            return f"page silent for {now - self.last_page_call:.0f}s"
        if self.page_at and now - self.page_at > PING_STALE_SECONDS:
            return f"no page report for {now - self.page_at:.0f}s"
        if p.get("visible") and p.get("frameAgeMs", 0) > FRAME_STALE_MS:
            return f"page visible but no frame for {p['frameAgeMs'] / 1000:.0f}s"
        if self.page_at and p.get("nodes", 1) < 20:
            return f"page has only {p.get('nodes')} elements"
        return None

    def _form(self):
        return getattr(self.api._window, "native", None)

    def ui(self, fn, timeout=UI_CALL_TIMEOUT):
        """Run fn(form) on the WinForms UI thread (WebView2 objects only work there).
        Raises TimeoutError if the UI thread does not answer: that alone would freeze
        the window, so it is logged as its own cause."""
        form = self._form()
        if form is None:
            raise RuntimeError("native window not ready")
        box = {}

        def call():
            try:
                box["value"] = fn(form)
            except Exception as e:      # noqa: BLE001 - reported to the caller
                box["error"] = e

        if not form.InvokeRequired:
            call()
        else:
            from System import Func, Type   # available once pywebview loaded pythonnet

            def invoke():
                try:
                    form.Invoke(Func[Type](call))
                except Exception as e:  # noqa: BLE001
                    box["error"] = e
            t = threading.Thread(target=invoke, daemon=True)
            t.start()
            t.join(timeout)
            if t.is_alive():
                raise TimeoutError(f"UI thread did not answer within {timeout}s")
        if "error" in box:
            raise box["error"]
        return box.get("value")

    # ---------- attach to WebView2 ----------
    def attach(self):
        """Hook WebView2 events. Called when the page has loaded (WebView2 exists)."""
        if self.attached:
            return
        try:
            info = self.ui(self._attach_on_ui)
            self.attached = True
            log.info("diag: attached to WebView2 %s", info)
        except Exception as e:  # noqa: BLE001
            log.error("diag: could not attach to WebView2: %r", e)
        self._report_old_crashes()

    def _attach_on_ui(self, form):
        wv = form.browser.webview
        core = wv.CoreWebView2
        info = {}
        try:
            info["runtime"] = str(core.Environment.BrowserVersionString)
            info["browserPid"] = int(core.BrowserProcessId)
            info["dataFolder"] = str(core.Environment.UserDataFolder)
        except Exception as e:  # noqa: BLE001
            info["infoError"] = repr(e)

        def on_failed(sender, args):
            self._on_process_failed(args)

        def on_handle_destroyed(sender, args):
            log.warning("diag: WebView2 control handle destroyed (form visible=%s, state=%s)",
                        _safe(lambda: form.Visible), _safe(lambda: form.WindowState))

        def on_form_handle_created(sender, args):
            log.warning("diag: window handle was re-created; WebView2 may lose its surface")

        def on_visible(sender, args):
            log.info("diag: WebView2 control visible=%s (form visible=%s, state=%s)",
                     _safe(lambda: wv.Visible), _safe(lambda: form.Visible),
                     _safe(lambda: form.WindowState))

        core.ProcessFailed += on_failed
        wv.HandleDestroyed += on_handle_destroyed
        form.HandleCreated += on_form_handle_created
        wv.VisibleChanged += on_visible
        self._handlers += [on_failed, on_handle_destroyed, on_form_handle_created, on_visible]
        return info

    def _on_process_failed(self, args):
        kind = _safe(lambda: str(args.ProcessFailedKind))
        reason = _safe(lambda: str(args.Reason))
        code = _safe(lambda: args.ExitCode)
        desc = _safe(lambda: str(args.ProcessDescription))
        self.failed_kind = kind
        log.error("diag: WebView2 PROCESS FAILED kind=%s reason=%s exitCode=%s desc=%s "
                  "(window visible=%s)", kind, reason, code, desc, self.api._window_visible)
        # Recover off the UI thread (we are inside a WebView2 event handler)
        threading.Thread(target=self._recover_after_failure, args=(kind,), daemon=True).start()

    def _recover_after_failure(self, kind):
        time.sleep(1)
        if kind and "BrowserProcess" in kind:
            # The whole WebView2 is gone; a reload can't work. Only a restart brings it back.
            log.error("diag: browser process gone, restarting the GUI")
            self.restart_gui("WebView2 browser process exited")
        elif kind and ("RenderProcess" in kind or "FrameRender" in kind):
            log.warning("diag: renderer gone, reloading the page")
            self.reload_page()
        else:
            log.info("diag: %s usually restarts by itself; checking the window", kind)
            self.check_later("after " + str(kind))

    def _report_old_crashes(self):
        """WebView2 writes crash dumps here. With a persistent data folder they survive,
        so a crash in an earlier session still shows up."""
        reports = self.data_dir / "EBWebView" / "Crashpad" / "reports"
        try:
            dumps = sorted(reports.glob("*.dmp"), key=lambda p: p.stat().st_mtime)
        except Exception:  # noqa: BLE001
            dumps = []
        if dumps:
            newest = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(dumps[-1].stat().st_mtime))
            log.warning("diag: %d WebView2 crash dump(s) in %s, newest %s",
                        len(dumps), reports, newest)
        else:
            log.info("diag: no WebView2 crash dumps in %s", reports)

    # ---------- health check after a show ----------
    def check_later(self, why, delay=CHECK_DELAY_SECONDS):
        self._check_seq += 1
        seq = self._check_seq
        t = threading.Timer(delay, self._check, args=(why, seq))
        t.daemon = True
        t.start()

    def _check(self, why, seq, attempt=0):
        if seq != self._check_seq or not self.api._window_visible:
            return   # a newer show replaced this check, or the window was hidden again
        with self._check_lock:
            result = self.probe()
        img = result.pop("_img", None)
        log.info("diag: health after %s: %s", why, result)
        if result["verdict"] in ("ok", "unknown"):
            return
        self._save_shot(img, why)
        # Recovery ladder
        if attempt == 0:
            log.warning("diag: window %s; trying repaint nudge", result["verdict"])
            self.api._nudge_repaint()
            self._retry(why, seq, 1, 1.5)
        elif attempt == 1:
            log.warning("diag: still %s after nudge; reloading the page", result["verdict"])
            self.reload_page()
            self._retry(why, seq, 2, 4)
        else:
            log.error("diag: still %s after reload; restarting the GUI", result["verdict"])
            self.restart_gui(f"window {result['verdict']} after reload")

    def _retry(self, why, seq, attempt, delay):
        t = threading.Timer(delay, self._check, args=(why, seq, attempt))
        t.daemon = True
        t.start()

    def probe(self):
        """What state is the window in? verdict: ok / blank / dead-page / ui-hung / unknown."""
        out = {}
        # 1. UI thread + WebView2 objects
        try:
            out.update(self.ui(_ui_state))
        except TimeoutError as e:
            out["verdict"] = "ui-hung"
            out["error"] = str(e)
            return out
        except Exception as e:  # noqa: BLE001
            out["uiError"] = repr(e)
        if out.get("core") is False:
            out["verdict"] = "dead-page"   # CoreWebView2 is gone (browser process / control)
            return out
        # 2. Page heartbeat: the page polls Python every second while visible
        age = time.time() - self.last_page_call if self.last_page_call else None
        out["heartbeatAge"] = round(age, 1) if age is not None else None
        # 3. Did it actually paint? Look at the pixels on screen.
        paint = self._paint_check(out.get("hwnd"))
        out.update({k: v for k, v in paint.items()})
        if paint.get("blank"):
            out["verdict"] = "blank"
        elif (age is not None and age > HEARTBEAT_STALE_SECONDS
              and self.page.get("visible", True)):
            # silence only counts if the page last said it was visible (hidden or
            # covered pages get their timers throttled by the browser)
            out["verdict"] = "dead-page"
        elif paint.get("blank") is None:
            out["verdict"] = "unknown"
        else:
            out["verdict"] = "ok"
        return out

    def _paint_check(self, hwnd):
        if not hwnd:
            return {"paint": "no hwnd"}
        user32 = ctypes.windll.user32
        rect = wintypes.RECT()
        user32.GetWindowRect(hwnd, ctypes.byref(rect))
        w, h = rect.right - rect.left, rect.bottom - rect.top
        if w < 100 or h < 100:
            return {"paint": f"window too small {w}x{h}", "blank": None}
        out = {}
        # PrintWindow asks DWM for the window's own content, even when MSFS covers it
        pimg = _print_window(hwnd, w, h)
        if pimg is not None:
            pimg = pimg.crop((8, TITLE_BAR_PX, w - 8, h - 8))
            out["printFrac"] = _bg_fraction(pimg)
        # When we are in front, the screen itself is the ground truth
        gimg = None
        if user32.GetForegroundWindow() == hwnd:
            try:
                from PIL import ImageGrab
                gimg = ImageGrab.grab(bbox=(rect.left + 8, rect.top + TITLE_BAR_PX,
                                            rect.right - 8, rect.bottom - 8), all_screens=True)
                out["screenFrac"] = _bg_fraction(gimg)
            except Exception as e:  # noqa: BLE001
                out["screenError"] = repr(e)
        if "screenFrac" in out:
            out["method"], frac, img = "screen", out["screenFrac"], gimg
        elif "printFrac" in out:
            out["method"], frac, img = "printwindow", out["printFrac"], pimg
        else:
            out["blank"] = None
            return out
        out["blank"] = frac >= BLANK_FRACTION
        out["_img"] = img
        return out

    def _save_shot(self, img, why):
        if img is None:
            return
        try:
            self.diag_dir.mkdir(exist_ok=True)
            name = time.strftime("blank_%Y%m%d_%H%M%S.png")
            img.save(self.diag_dir / name)
            log.warning("diag: saved screenshot %s (%s)", self.diag_dir / name, why)
        except Exception as e:  # noqa: BLE001
            log.error("diag: could not save screenshot: %r", e)

    # ---------- recovery ----------
    def reload_page(self):
        try:
            self.api._window.load_url(self.index_path)
            log.info("diag: page reload requested")
        except Exception as e:  # noqa: BLE001
            log.error("diag: reload failed: %r", e)

    def restart_gui(self, why):
        """Start a fresh GUI process and exit this one (WebView2 can't be rebuilt in place)."""
        log.error("diag: restarting GUI (%s)", why)
        try:
            lock = getattr(self.api, "_lock_socket", None)
            if lock:
                lock.close()   # free the single-instance port for the new process
            if getattr(sys, "frozen", False):
                cmd = [sys.executable] + self.restart_args
            else:
                cmd = [sys.executable, str(Path(__file__).resolve().parent / "gui.py")] + self.restart_args
            subprocess.Popen(cmd, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                             close_fds=True)
        except Exception as e:  # noqa: BLE001
            log.error("diag: could not start a new GUI: %r", e)
            return
        self.api._close_app()

    # ---------- reproduction ----------
    def _move_around(self, cycle):
        """Move the window like a user would: real title-bar drags with the mouse, plain
        moves, jumps to the other monitor (DPI change) and maximize/restore."""
        w = self.api._window
        screens = []
        try:
            import webview
            screens = list(webview.screens or [])
        except Exception:  # noqa: BLE001
            pass
        actions = []
        for _ in range(random.randint(2, 5)):
            r = random.random()
            try:
                if r < 0.45:
                    actions.append("drag" if self._real_drag() else "drag-skipped")
                elif r < 0.75 and screens:
                    sc = random.choice(screens)
                    x = sc.x + random.randint(0, max(0, sc.width - w.width))
                    y = sc.y + random.randint(0, max(0, sc.height - w.height))
                    w.move(x, y)
                    actions.append(f"move({x},{y})")
                elif r < 0.9:
                    w.maximize()
                    time.sleep(random.uniform(0.3, 1.5))
                    w.restore()
                    actions.append("max/restore")
                else:
                    self.api._center_window()
                    actions.append("center")
            except Exception as e:  # noqa: BLE001
                actions.append(f"error {e!r}")
            time.sleep(random.uniform(0.2, 1.2))
        log.info("diag: STRESS %d moves: %s", cycle, ", ".join(actions))

    def _sim_actions(self):
        """Bring MSFS to the front, minimize it, then start the launcher again (a second
        launch asks this GUI to show itself, centered). Returns what was done."""
        done = []
        hwnd = _find_window_of(self.api._sim_exe)
        user32 = ctypes.windll.user32
        if hwnd:
            user32.ShowWindow(hwnd, 9)                 # SW_RESTORE
            user32.SetForegroundWindow(hwnd)
            done.append("sim front")
            time.sleep(random.uniform(1.0, 4.0))
            if random.random() < 0.7:
                user32.ShowWindow(hwnd, 6)             # SW_MINIMIZE
                done.append("sim minimized")
                time.sleep(random.uniform(0.5, 2.0))
        else:
            done.append("sim window not found")
        try:
            if getattr(sys, "frozen", False):
                cmd = [sys.executable] + self.restart_args
            else:
                cmd = [sys.executable, str(Path(__file__).resolve().parent / "gui.py")] + self.restart_args
            subprocess.Popen(cmd, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            done.append("launcher started again")
        except Exception as e:  # noqa: BLE001
            done.append(f"second launch failed {e!r}")
        return ", ".join(done)

    def _real_drag(self):
        """Drag the title bar with the real mouse (goes through Windows' move loop, unlike
        a programmatic move). Only when our window is in front."""
        try:
            hwnd = self.ui(lambda f: int(f.Handle.ToInt64()))
        except Exception:  # noqa: BLE001
            return False
        user32 = ctypes.windll.user32
        user32.SetForegroundWindow(hwnd)
        time.sleep(0.15)
        if user32.GetForegroundWindow() != hwnd:
            return False
        rect = wintypes.RECT()
        user32.GetWindowRect(hwnd, ctypes.byref(rect))
        sx, sy = rect.left + 300, rect.top + 15          # title bar, away from the buttons
        vx, vy = user32.GetSystemMetrics(76), user32.GetSystemMetrics(77)   # virtual screen
        vw, vh = user32.GetSystemMetrics(78), user32.GetSystemMetrics(79)
        tx = random.randint(vx + 320, vx + vw - 900)
        ty = random.randint(vy + 20, vy + vh - 400)
        user32.SetCursorPos(sx, sy)
        time.sleep(0.05)
        user32.mouse_event(0x0002, 0, 0, 0, 0)          # left down
        steps = random.randint(8, 25)
        for k in range(1, steps + 1):
            user32.SetCursorPos(sx + (tx - sx) * k // steps, sy + (ty - sy) * k // steps)
            time.sleep(random.uniform(0.01, 0.04))
        user32.mouse_event(0x0004, 0, 0, 0, 0)          # left up
        return True

    def stress(self, cycles):
        """Hide and show the window by itself, the way the tray does, to reproduce the bug.
        Alternates the two hide paths: minimize button (-> tray) and close button (-> tray)."""
        if self.stress_running:
            return
        self.stress_running = True

        def run():
            log.info("diag: STRESS start, %d cycles", cycles)
            blank_at = None
            for i in range(1, cycles + 1):
                if not self.api._running:
                    break
                try:
                    self.api._show_window()          # like a tray click
                    time.sleep(0.8)
                    self._move_around(i)
                    time.sleep(CHECK_DELAY_SECONDS)
                    with self._check_lock:
                        r = self.probe()
                    img = r.pop("_img", None)
                    log.info("diag: STRESS %d/%d %s", i, cycles, r)
                    if r["verdict"] not in ("ok", "unknown"):
                        blank_at = i
                        self._save_shot(img, f"stress cycle {i}")
                        break
                    time.sleep(random.uniform(0.3, 2.0))
                    if i % 2:
                        self.api._window.minimize()   # minimize button -> on_minimized hides to tray
                    else:
                        self.api._window.hide()       # close button path -> hide to tray
                        self.api._window_visible = False
                    time.sleep(random.uniform(1.0, 6.0))
                    # MSFS in front / minimized, then the launcher started again (= show)
                    sim = self._sim_actions()
                    if sim:
                        log.info("diag: STRESS %d sim: %s", i, sim)
                        time.sleep(CHECK_DELAY_SECONDS + 1)
                        with self._check_lock:
                            r = self.probe()
                        img = r.pop("_img", None)
                        log.info("diag: STRESS %d/%d after sim %s", i, cycles, r)
                        if r["verdict"] not in ("ok", "unknown"):
                            blank_at = i
                            self._save_shot(img, f"stress cycle {i} after sim actions")
                            break
                        time.sleep(random.uniform(0.5, 2.0))
                        self.api._window.minimize()
                        time.sleep(random.uniform(1.0, 3.0))
                except Exception as e:  # noqa: BLE001
                    log.error("diag: STRESS %d error %r", i, e)
            if blank_at:
                log.error("diag: STRESS reproduced the bug at cycle %d; running recovery", blank_at)
                self.check_later(f"stress cycle {blank_at}", delay=0.1)
            else:
                log.info("diag: STRESS done, no blank window in %d cycles", cycles)
            self.stress_running = False

        threading.Thread(target=run, daemon=True).start()


def _find_window_of(exe_name):
    """Largest visible top-level window owned by a process with this image name."""
    user32, kernel32 = ctypes.windll.user32, ctypes.windll.kernel32
    found = []
    target = exe_name.lower()

    @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    def cb(hwnd, _):
        if not user32.IsWindowVisible(hwnd) or user32.GetWindowTextLengthW(hwnd) == 0:
            return True
        pid = wintypes.DWORD()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        h = kernel32.OpenProcess(0x1000, False, pid.value)   # QUERY_LIMITED_INFORMATION
        if h:
            buf = ctypes.create_unicode_buffer(512)
            size = wintypes.DWORD(512)
            if kernel32.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(size)):
                if buf.value.lower().endswith("\\" + target):
                    r = wintypes.RECT()
                    user32.GetWindowRect(hwnd, ctypes.byref(r))
                    found.append(((r.right - r.left) * (r.bottom - r.top), hwnd))
            kernel32.CloseHandle(h)
        return True

    try:
        user32.EnumWindows(cb, 0)
    except Exception:  # noqa: BLE001
        return None
    return max(found)[1] if found else None


def _bg_fraction(img):
    small = img.convert("RGB").resize((160, 100))
    px = list(small.getdata())
    bg = sum(1 for p in px if all(abs(p[i] - BG_RGB[i]) <= BLANK_TOLERANCE for i in range(3)))
    return round(bg / len(px), 3)


def _set_gdi_signatures(user32, gdi32):
    """64-bit handles: without these, ctypes would truncate HDC/HBITMAP to 32-bit ints."""
    H, HDC, HWND, HBM = wintypes.HANDLE, wintypes.HDC, wintypes.HWND, wintypes.HBITMAP
    user32.GetWindowDC.argtypes, user32.GetWindowDC.restype = [HWND], HDC
    user32.ReleaseDC.argtypes = [HWND, HDC]
    user32.PrintWindow.argtypes, user32.PrintWindow.restype = [HWND, HDC, wintypes.UINT], wintypes.BOOL
    gdi32.CreateCompatibleDC.argtypes, gdi32.CreateCompatibleDC.restype = [HDC], HDC
    gdi32.CreateCompatibleBitmap.argtypes = [HDC, ctypes.c_int, ctypes.c_int]
    gdi32.CreateCompatibleBitmap.restype = HBM
    gdi32.SelectObject.argtypes, gdi32.SelectObject.restype = [HDC, H], H
    gdi32.DeleteObject.argtypes = [H]
    gdi32.DeleteDC.argtypes = [HDC]
    gdi32.GetDIBits.argtypes = [HDC, HBM, wintypes.UINT, wintypes.UINT, ctypes.c_void_p,
                                ctypes.c_void_p, wintypes.UINT]


def _print_window(hwnd, w, h):
    """Window content via PrintWindow(PW_RENDERFULLCONTENT) as a PIL image, or None."""
    try:
        from PIL import Image
        user32, gdi32 = ctypes.windll.user32, ctypes.windll.gdi32
        _set_gdi_signatures(user32, gdi32)
        hwnd_dc = user32.GetWindowDC(hwnd)
        mem_dc = gdi32.CreateCompatibleDC(hwnd_dc)
        bmp = gdi32.CreateCompatibleBitmap(hwnd_dc, w, h)
        old = gdi32.SelectObject(mem_dc, bmp)
        ok = user32.PrintWindow(hwnd, mem_dc, 2)   # 2 = PW_RENDERFULLCONTENT

        class BITMAPINFOHEADER(ctypes.Structure):
            _fields_ = [("biSize", wintypes.DWORD), ("biWidth", wintypes.LONG),
                        ("biHeight", wintypes.LONG), ("biPlanes", wintypes.WORD),
                        ("biBitCount", wintypes.WORD), ("biCompression", wintypes.DWORD),
                        ("biSizeImage", wintypes.DWORD), ("biXPelsPerMeter", wintypes.LONG),
                        ("biYPelsPerMeter", wintypes.LONG), ("biClrUsed", wintypes.DWORD),
                        ("biClrImportant", wintypes.DWORD)]
        bih = BITMAPINFOHEADER(ctypes.sizeof(BITMAPINFOHEADER), w, -h, 1, 32, 0, 0, 0, 0, 0, 0)
        buf = ctypes.create_string_buffer(w * h * 4)
        gdi32.GetDIBits(mem_dc, bmp, 0, h, buf, ctypes.byref(bih), 0)
        gdi32.SelectObject(mem_dc, old)
        gdi32.DeleteObject(bmp)
        gdi32.DeleteDC(mem_dc)
        user32.ReleaseDC(hwnd, hwnd_dc)
        if not ok:
            return None
        return Image.frombuffer("RGB", (w, h), buf, "raw", "BGRX", 0, 1)
    except Exception:  # noqa: BLE001
        return None


def _ui_state(form):
    """Runs on the UI thread."""
    wv = form.browser.webview
    core = None
    try:
        core = wv.CoreWebView2
    except Exception:  # noqa: BLE001
        pass
    return {
        "core": core is not None,
        "ctlVisible": _safe(lambda: bool(wv.Visible)),
        "formVisible": _safe(lambda: bool(form.Visible)),
        "state": _safe(lambda: str(form.WindowState)),
        "hwnd": _safe(lambda: int(form.Handle.ToInt64())),
    }


def _safe(fn):
    try:
        return fn()
    except Exception as e:  # noqa: BLE001
        return f"<{type(e).__name__}>"

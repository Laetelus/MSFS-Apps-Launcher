
"""Window control for launched apps (Windows only, standard library only).

Public API:
    start_window_watcher(name, proc_name, mode="minimized", timeout=30)
        Starts a background thread that finds the app's windows and sets them
        to "minimized" or a normal (restored) window. Returns the thread.
    start_tray_closer(name, proc_name, on_quit=None, stop=None)
        Starts a background thread that closes the app's main window once, for apps
        that keep running in the system tray when their X button is clicked.
    enforce_window(...) / close_to_tray(...)
        Same things, but blocking. Useful for tests.

Standalone test against an app that is already running:
    python window_ctrl.py SomeApp.exe minimized
    python window_ctrl.py SomeApp.exe tray
"""
import csv
import ctypes
import logging
import subprocess
import sys
import threading
import time
from ctypes import wintypes

log = logging.getLogger("launcher")  # same logger as launcher.py, so one log file
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)

SW_SHOWNORMAL = 1
SW_SHOWMINNOACTIVE = 7   # minimize without stealing focus from the sim
GW_OWNER = 4
WM_CLOSE = 0x0010        # what a click on the X button normally ends up sending

user32 = ctypes.windll.user32
WNDENUMPROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
user32.EnumWindows.argtypes = [WNDENUMPROC, wintypes.LPARAM]
user32.IsWindowVisible.argtypes = [wintypes.HWND]
user32.GetWindow.argtypes = [wintypes.HWND, wintypes.UINT]
user32.GetWindow.restype = wintypes.HWND
user32.GetWindowThreadProcessId.argtypes = [
    wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
user32.PostMessageW.argtypes = [
    wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
user32.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]


def pids_for(exe_name):
    """PIDs of all running processes with this image name."""
    out = subprocess.run(
        ["tasklist", "/FI", f"IMAGENAME eq {exe_name}", "/FO", "CSV", "/NH"],
        capture_output=True, text=True, creationflags=NO_WINDOW,
    ).stdout
    return {int(r[1]) for r in csv.reader(out.splitlines())
            if len(r) > 1 and r[1].isdigit()}


def windows_for(pids):
    """Visible, top-level (unowned) windows belonging to these PIDs."""
    found = []

    def cb(hwnd, _):
        if user32.IsWindowVisible(hwnd) and not user32.GetWindow(hwnd, GW_OWNER):
            pid = wintypes.DWORD()
            user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
            if pid.value in pids:
                found.append(hwnd)
        return True

    user32.EnumWindows(WNDENUMPROC(cb), 0)
    return found


def enforce_window(name, proc_name, mode="minimized", timeout=30):
    """Watch for the app's windows and set each new one once. Blocks."""
    mode = "minimized" if mode == "minimized" else "normal"
    flag = SW_SHOWMINNOACTIVE if mode == "minimized" else SW_SHOWNORMAL
    handled = set()
    deadline = time.time() + timeout
    while time.time() < deadline:
        for hwnd in windows_for(pids_for(proc_name)):
            if hwnd not in handled:
                user32.ShowWindow(hwnd, flag)
                handled.add(hwnd)
                log.info("%s: window set to %s", name, mode)
        time.sleep(0.5)
    if not handled:
        log.info("%s: no window found within %ss", name, timeout)


def start_window_watcher(name, proc_name, mode="minimized", timeout=30):
    """Run enforce_window in a background thread."""
    t = threading.Thread(
        target=enforce_window, args=(name, proc_name, mode, timeout), daemon=True)
    t.start()
    return t


def window_area(hwnd):
    r = wintypes.RECT()
    user32.GetWindowRect(hwnd, ctypes.byref(r))
    return max(0, r.right - r.left) * max(0, r.bottom - r.top)


def close_to_tray(name, proc_name, on_quit=None, stop=None,
                  timeout=60, settle=2.0, verify=6.0):
    """Close the app's main window once, so the app goes to the system tray. Blocks.

    Waits for a window that has stayed open for `settle` seconds (so a splash screen is
    left alone), closes it once, then watches for `verify` seconds. It never closes a
    second window, so reopening the app from the tray works normally.

    on_quit: called if the app quit instead of going to the tray.
    stop:    threading.Event, set when the sim exits. Nothing is done after that, so an
             app the launcher is shutting down is not mistaken for one that quit.
    Returns "tray", "quit", "open" (window did not close), "none" (no window) or "stopped".
    """
    stop = stop or threading.Event()
    first_seen = {}                       # hwnd -> when it was first seen
    target = None
    deadline = time.time() + timeout
    while target is None:
        if stop.is_set():
            return "stopped"
        if time.time() >= deadline:
            log.info("%s: no window to close to tray within %ss", name, timeout)
            return "none"
        now = time.time()
        visible = windows_for(pids_for(proc_name))
        first_seen = {h: first_seen.get(h, now) for h in visible}   # forget closed windows
        settled = [h for h in visible if now - first_seen[h] >= settle]
        if settled:
            target = max(settled, key=window_area)                  # the main window
        else:
            stop.wait(0.5)

    user32.PostMessageW(target, WM_CLOSE, 0, 0)

    deadline = time.time() + verify
    while time.time() < deadline:
        if stop.wait(0.5):
            return "stopped"
        pids = pids_for(proc_name)
        if stop.is_set():                 # the sim may have exited during the check above
            return "stopped"
        if not pids:
            log.info("%s: quit instead of going to the tray (does it support "
                     "closing to tray?)", name)
            if on_quit:
                on_quit()
            return "quit"

    if target in windows_for(pids):
        user32.ShowWindow(target, SW_SHOWMINNOACTIVE)
        log.info("%s: window did not close, minimized it instead", name)
        return "open"
    log.info("%s: window closed to tray", name)
    return "tray"


def start_tray_closer(name, proc_name, on_quit=None, stop=None):
    """Run close_to_tray in a background thread."""
    def work():
        try:
            close_to_tray(name, proc_name, on_quit, stop)
        except Exception as exc:
            log.info("%s: close to tray failed: %s", name, exc)
    t = threading.Thread(target=work, daemon=True)
    t.start()
    return t


if __name__ == "__main__":
    if len(sys.argv) < 2:
        sys.exit("usage: python window_ctrl.py ProcessName.exe [minimized|normal|tray]")
    logging.basicConfig(level=logging.INFO, format="%(asctime)s  %(message)s")
    mode = sys.argv[2] if len(sys.argv) > 2 else "minimized"
    if mode == "tray":
        close_to_tray(sys.argv[1], sys.argv[1], timeout=10)
    else:
        enforce_window(sys.argv[1], sys.argv[1], mode, timeout=10)

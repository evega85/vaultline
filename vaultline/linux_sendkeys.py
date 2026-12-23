"""Typing into another window on Linux (KDE Plasma, Wayland): the same functions as sendkeys.py.

- Windows: KWin reports the active window and closed windows to us over D-Bus (a small KWin script),
  and activates a window when asked. A window is a small int handle here, as a Windows HWND is.
- Keys: the desktop's Remote Desktop portal (org.freedesktop.portal.RemoteDesktop), keyboard only.
  The first time, KDE asks the user to allow it ("Remember" keeps the answer: its restore token is
  stored in the config). Characters go as keysyms, so the keyboard layout doesn't matter.

The portal is spoken to with jeepney: its calls need exact D-Bus types (unsigned ints), which
PySide6's D-Bus can't send, and the keys must come from the connection that started the session.
Nothing typed is ever logged or kept after typing.
"""
from __future__ import annotations

import json
import os
import secrets
import shutil
import tempfile
import threading
import time
from pathlib import Path
from typing import Callable

from PySide6.QtCore import ClassInfo, QEventLoop, QObject, QTimer, Signal, Slot
from PySide6.QtDBus import QDBusConnection, QDBusInterface
from PySide6.QtWidgets import QApplication

from .autotype import VK_RETURN, VK_SPACE, VK_TAB

IFACE = "io.vaultline.Windows"
PATH = "/io/vaultline/Windows"

# never windows to fill into: the panel, launcher, desktop and the like
SHELL_CLASSES = {"plasmashell", "org.kde.plasmashell", "krunner", "org.kde.krunner", "ksmserver-logout-greeter",
                 "org.kde.ksmserver-logout-greeter", "kwin_wayland", "org.kde.kwin", "polkit-kde-authentication-agent-1",
                 "org.kde.polkit-kde-authentication-agent-1", "xdg-desktop-portal-kde",
                 "org.freedesktop.impl.portal.desktop.kde"}

XK_TAB, XK_RETURN, XK_SPACE = 0xFF09, 0xFF0D, 0x0020
_VK_KEYSYMS = {VK_TAB: XK_TAB, VK_RETURN: XK_RETURN, VK_SPACE: XK_SPACE}

_WATCH = r"""
const SVC = %(svc)s, PATH = %(path)s, IFACE = %(iface)s;
function info(w) {
    return w ? {id: String(w.internalId), c: w.caption, pid: w.pid, cls: w.resourceClass,
                normal: w.normalWindow, skip: w.skipTaskbar, min: w.minimized} : null;
}
function send(ev, w) { callDBus(SVC, PATH, IFACE, "window", JSON.stringify({ev: ev, w: info(w)})); }
function hook(w) {
    send("known", w);
    w.captionChanged.connect(() => send("known", w));
    w.minimizedChanged.connect(() => send("known", w));
}
workspace.windowList().forEach(hook);
workspace.windowAdded.connect(hook);
workspace.windowRemoved.connect(w => send("removed", w));
workspace.windowActivated.connect(w => send("active", w));
send("active", workspace.activeWindow);
"""

_ACTIVATE = r"""
for (const w of workspace.windowList()) {
    if (String(w.internalId) === %(id)s) {
        if (w.minimized) w.minimized = false;
        workspace.activeWindow = w;
    }
}
"""


# ---- windows, as KWin reports them -----------------------------------------------------------
class _Windows(QObject):
    """Every window KWin knows, by handle, and which one is active. Lives on the Qt thread; the
    typing thread only reads `active` (an int), which is safe."""

    def __init__(self):
        super().__init__()
        self.handles: dict[str, int] = {}   # KWin internal id -> our handle
        self.info: dict[int, dict] = {}      # handle -> {"id", "c", "pid", "cls", "normal", "skip", "min"}
        self.active = 0
        self.listeners: list[Callable[[int], None]] = []
        self._next = 1
        self._bus = QDBusConnection.sessionBus()
        self._receiver = _Receiver(self)
        self._bus.registerObject(PATH, self._receiver, QDBusConnection.ExportAllSlots)
        self._kwin = QDBusInterface("org.kde.KWin", "/Scripting", "org.kde.kwin.Scripting", self._bus)
        self._dir = Path(tempfile.mkdtemp(prefix="vaultline-windows-"))
        self._ids = 0
        self._watch = f"vaultline-{os.getpid()}-windows"
        self._run(self._watch, _WATCH % {"svc": json.dumps(self._bus.baseService()), "path": json.dumps(PATH),
                                         "iface": json.dumps(IFACE)}, unload_ms=None)
        app = QApplication.instance()
        if app is not None:
            app.aboutToQuit.connect(self.shutdown)

    def _handle(self, kwin_id: str) -> int:
        h = self.handles.get(kwin_id)
        if h is None:
            h = self.handles[kwin_id] = self._next
            self._next += 1
        return h

    def report(self, text: str) -> None:
        try:
            d = json.loads(text)
        except ValueError:
            return
        w = d.get("w")
        if d.get("ev") == "active":
            self.active = self._handle(w["id"]) if w else 0
            if w:
                self.info[self.active] = w
            for f in list(self.listeners):
                f(self.active)
        elif w and d.get("ev") == "known":
            self.info[self._handle(w["id"])] = w
        elif w and d.get("ev") == "removed":
            h = self.handles.pop(w["id"], 0)
            self.info.pop(h, None)
            if self.active == h:
                self.active = 0

    def activate(self, hwnd: int) -> None:
        w = self.info.get(hwnd)
        if w is None:
            return
        self._ids += 1
        self._run(f"vaultline-{os.getpid()}-activate-{self._ids}", _ACTIVATE % {"id": json.dumps(w["id"])})

    def _run(self, name: str, source: str, unload_ms: int | None = 3000) -> None:
        path = self._dir / f"{name}.js"
        path.write_text(source, encoding="utf-8")
        args = self._kwin.call("loadScript", str(path), name).arguments()
        if not args or not isinstance(args[0], int) or args[0] < 0:
            return
        self._kwin.call("start")  # (not Script<id>.run: KWin reuses ids, see kwin_place)
        if unload_ms is not None:
            QTimer.singleShot(unload_ms, lambda: (self._kwin.call("unloadScript", name), path.unlink(missing_ok=True)))

    def shutdown(self) -> None:
        self._kwin.call("unloadScript", self._watch)
        shutil.rmtree(self._dir, ignore_errors=True)


@ClassInfo({"D-Bus Interface": IFACE})
class _Receiver(QObject):
    def __init__(self, windows: _Windows):
        super().__init__()
        self._windows = windows

    @Slot(str)
    def window(self, text: str) -> None:
        self._windows.report(text)


_windows: _Windows | None = None


def _wins() -> _Windows | None:
    """Started on first use, from the Qt thread (the ForegroundWatcher, made at startup)."""
    global _windows
    if _windows is None and threading.current_thread() is threading.main_thread():
        try:
            _windows = _Windows()
        except Exception:
            _windows = None
    return _windows


def foreground_window() -> int:
    w = _wins()
    return w.active if w is not None else 0


def window_title(hwnd: int) -> str:
    w = _wins()
    return (w.info.get(hwnd) or {}).get("c", "") if w is not None and hwnd else ""


def window_class(hwnd: int) -> str:
    w = _wins()
    return (w.info.get(hwnd) or {}).get("cls", "") if w is not None and hwnd else ""


def window_pid(hwnd: int) -> int:
    w = _wins()
    return int((w.info.get(hwnd) or {}).get("pid", 0)) if w is not None and hwnd else 0


def is_window(hwnd: int) -> bool:
    w = _wins()
    return bool(w is not None and hwnd and hwnd in w.info)


def is_own(hwnd: int) -> bool:
    return window_pid(hwnd) == os.getpid()


def is_fill_target(hwnd: int) -> bool:
    w = _wins()
    if w is None or not hwnd:
        return False
    i = w.info.get(hwnd)
    return bool(i and i.get("normal") and not i.get("skip") and i.get("pid") != os.getpid()
                and i.get("cls", "") not in SHELL_CLASSES and i.get("c", "").strip())


def bring_to_front(hwnd: int, timeout: float = 1.0) -> bool:
    """Ask KWin to activate `hwnd` and wait (briefly, still serving the Qt loop) until it says so."""
    w = _wins()
    if w is None or not is_window(hwnd):
        return False
    w.activate(hwnd)
    loop = QEventLoop()
    end = time.monotonic() + timeout
    while w.active != hwnd and time.monotonic() < end:
        loop.processEvents(QEventLoop.AllEvents, 20)
        time.sleep(0.01)
    return w.active == hwnd


def runs_above_us(hwnd: int) -> bool:
    return False  # no integrity levels: the portal types into any window


def modifiers_down() -> bool:
    return False  # not readable for other apps on Wayland; the portal's keys don't mix with held ones


class ForegroundWatcher:
    """Remembers the last window in front that could be filled (not ours, not the panel)."""

    def __init__(self):
        self.last = 0
        self._own_at = 0.0
        w = _wins()
        if w is None:
            return
        w.listeners.append(self._on_active)
        if is_fill_target(w.active):
            self.last = w.active

    def _on_active(self, hwnd: int) -> None:
        w = _wins()
        info = (w.info.get(hwnd) if w is not None else None) or {}
        if info.get("pid") == os.getpid():
            self._own_at = time.monotonic()
            return
        if not is_fill_target(hwnd):
            return
        if time.monotonic() - self._own_at > 1.0:
            self.last = hwnd
            return
        # KWin flicks focus through other windows while Vaultline's panel opens or closes: only a window
        # that is still in front a moment later counts as the one you came from.
        def settle(h=hwnd):
            if w is not None and w.active == h and is_fill_target(h):
                self.last = h
        QTimer.singleShot(600, settle)

    def target(self) -> int:
        return self.last if self.last and is_fill_target(self.last) else 0

    def stop(self) -> None:
        w = _wins()
        if w is not None and self._on_active in w.listeners:
            w.listeners.remove(self._on_active)


# ---- keys, through the Remote Desktop portal -------------------------------------------------
class PortalKeyboard:
    """One portal session (keyboard only) on its own D-Bus connection. start() may show KDE's
    permission dialog, so it runs off the Qt thread; keysym() is called from the typing thread."""

    def __init__(self):
        self.ready = False
        self.restore_token = ""
        self._conn = None
        self._session = ""
        self._lock = threading.Lock()

    def start(self, timeout: float = 120.0) -> str:
        """Open the session; "" when it's ready, else why not."""
        from jeepney import DBusAddress, MatchRule, new_method_call
        from jeepney.bus_messages import message_bus
        from jeepney.io.blocking import open_dbus_connection
        with self._lock:
            if self.ready:
                return ""
            try:
                if self._conn is None:
                    self._conn = open_dbus_connection(bus="SESSION")
                conn = self._conn
                portal = DBusAddress("/org/freedesktop/portal/desktop", bus_name="org.freedesktop.portal.Desktop",
                                     interface="org.freedesktop.portal.RemoteDesktop")
                sender = conn.unique_name[1:].replace(".", "_")

                def request(method: str, signature: str, body: tuple, options: dict, wait: float) -> tuple[int, dict]:
                    token = "vaultline" + secrets.token_hex(6)
                    options = {**options, "handle_token": ("s", token)}
                    path = f"/org/freedesktop/portal/desktop/request/{sender}/{token}"
                    rule = MatchRule(type="signal", interface="org.freedesktop.portal.Request", member="Response",
                                     path=path)
                    conn.send_and_get_reply(message_bus.AddMatch(rule))
                    try:
                        with conn.filter(rule) as queue:
                            conn.send_and_get_reply(new_method_call(portal, method, signature, (*body, options)))
                            reply = conn.recv_until_filtered(queue, timeout=wait)
                    finally:
                        conn.send_and_get_reply(message_bus.RemoveMatch(rule))
                    code, results = reply.body
                    return code, {k: v[1] for k, v in results.items()}

                code, res = request("CreateSession", "a{sv}", (),
                                    {"session_handle_token": ("s", "vaultline" + secrets.token_hex(6))}, 10)
                if code != 0:
                    return "The desktop refused a typing session."
                self._session = res["session_handle"]
                select = {"types": ("u", 1), "persist_mode": ("u", 2)}  # keyboard; remembered until revoked
                if self.restore_token:
                    select["restore_token"] = ("s", self.restore_token)
                code, _ = request("SelectDevices", "oa{sv}", (self._session,), select, 10)
                if code != 0:
                    return "The desktop refused keyboard access."
                code, res = request("Start", "osa{sv}", (self._session, ""), {}, timeout)
                if code == 1:
                    return "Typing wasn't allowed. Press Fill again and choose Allow (and Remember)."
                if code != 0 or not int(res.get("devices", 0)) & 1:
                    return "The desktop didn't allow typing."
                token = res.get("restore_token", "")
                if token:
                    self.restore_token = token  # saved by token_saver, on the Qt thread
                self.ready = True
                return ""
            except TimeoutError:
                return "No answer from the desktop's permission dialog."
            except Exception as exc:  # no portal, no D-Bus...
                self._reset()
                return f"Typing isn't available here ({type(exc).__name__})."

    def keysym(self, sym: int) -> bool:
        from jeepney import DBusAddress, new_method_call
        with self._lock:
            if not self.ready:
                return False
            portal = DBusAddress("/org/freedesktop/portal/desktop", bus_name="org.freedesktop.portal.Desktop",
                                 interface="org.freedesktop.portal.RemoteDesktop")
            try:
                for state in (1, 0):
                    reply = self._conn.send_and_get_reply(new_method_call(
                        portal, "NotifyKeyboardKeysym", "oa{sv}iu", (self._session, {}, sym, state)))
                    if reply.header.message_type.name == "error":
                        self._reset()
                        return False
            except Exception:
                self._reset()
                return False
            return True

    def _reset(self) -> None:
        self.ready = False
        self._session = ""
        if self._conn is not None:
            try:
                self._conn.close()
            except Exception:
                pass
        self._conn = None


keyboard = PortalKeyboard()


def keysym_for(ch: str) -> int:
    o = ord(ch)
    if 0x20 <= o <= 0x7E or 0xA0 <= o <= 0xFF:
        return o  # Latin-1 keysyms are the code points
    return 0x01000000 | o  # Unicode keysym


def send_vk(vk: int) -> bool:
    sym = _VK_KEYSYMS.get(vk)
    return sym is not None and keyboard.keysym(sym)


def send_char(ch: str) -> bool:
    if ch == "\t":
        return send_vk(VK_TAB)
    if ch in "\r\n":
        return True  # fill only: a line break never becomes Enter
    return keyboard.keysym(keysym_for(ch))


class _Bridge(QObject):
    done = Signal(object, bool, str)  # callback, ok, why


_bridge: _Bridge | None = None
token_saver: Callable[[str], None] | None = None  # stores keyboard.restore_token (called on the Qt thread)


def keyboard_ready() -> bool:
    return keyboard.ready


def _finished(callback, ok: bool, why: str) -> None:
    if ok and token_saver is not None and keyboard.restore_token:
        token_saver(keyboard.restore_token)
    callback(ok, why)


def prepare_keyboard(callback: Callable[[bool, str], None]) -> None:
    """Open the portal session in the background (KDE may ask the user); then callback(ok, why) on
    the Qt thread."""
    global _bridge
    if _bridge is None:
        _bridge = _Bridge()
        _bridge.done.connect(_finished)

    def run():
        why = keyboard.start()
        _bridge.done.emit(callback, not why, why)

    threading.Thread(target=run, name="portal", daemon=True).start()

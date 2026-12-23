"""KDE Plasma on Wayland: Vaultline's windows are placed by KWin.

Native Wayland ignores a window moving itself: the floating icon landed mid-screen, the panel could not
open beside it and a remembered position was lost. Here KWin does it instead:

- every move(), setGeometry() or restoreGeometry() the app makes on a watched window (and every show
  after one) becomes a one-off KWin script that sets the window's position and keep-above;
- Qt's own position changes are not sent: Qt Wayland jumps a window to its new screen's corner when it
  changes screens, which would fight KWin. Qt is put back to the position KWin has instead;
- a watcher script reports where the user dragged or resized a window back over D-Bus, and the
  widget is moved there in Qt as well, so pos() stays true for the code that places the panel;
- it gives the focus back when the icon takes it by being shown;
- it also reports the part of each screen that is free of taskbars, which Qt can't see on Wayland, at
  the start and whenever a screen, its zoom or a taskbar changes.

Windows are told apart by process id and title ("Vaultline", "Vaultline icon").
Everything here is unused off KDE Wayland.
"""
from __future__ import annotations

import itertools
import json
import os
import shutil
import sys
import tempfile
from pathlib import Path

from PySide6.QtCore import ClassInfo, QEvent, QObject, QPoint, QRect, Qt, QTimer, Signal, Slot
from PySide6.QtDBus import QDBusConnection, QDBusInterface
from PySide6.QtGui import QGuiApplication
from PySide6.QtWidgets import QWidget

IFACE = "io.vaultline.Placer"
PATH = "/io/vaultline/Placer"
UNLOAD_MS = 3000  # a one-off script stays loaded this long, to catch a window that is still being shown

_WATCH = r"""
const P = %(pid)d, SVC = %(svc)s, PATH = %(path)s, IFACE = %(iface)s, ICON = %(icon)s, KEY = "vaultline%(gen)d";
function ours(w) { return w.pid === P && %(names)s.indexOf(w.caption) >= 0; }
function report(w, done) {
    // `done`: the drag just ended. KWin may still say the window is being moved at this moment, and the
    // final spot must not be lost (the icon then went back to where it was before the drag).
    if (!ours(w) || w.maximizeMode !== 0 || w.fullScreen || w.minimized || (!done && (w.move || w.resize))) return;
    const g = w.frameGeometry;
    callDBus(SVC, PATH, IFACE, "report", JSON.stringify({c: w.caption, x: g.x, y: g.y, w: g.width, h: g.height}));
}
function iconRules(w) {
    if (w.pid !== P || w.caption !== ICON) return;
    w.keepAbove = true; w.skipTaskbar = true; w.skipSwitcher = true; w.skipPager = true; w.onAllDesktops = true;
}
function hook(w) {
    if (w.pid !== P || w[KEY]) return;
    w[KEY] = true;
    iconRules(w);
    w.captionChanged.connect(() => iconRules(w));
    w.interactiveMoveResizeFinished.connect(() => report(w, true));
    w.frameGeometryChanged.connect(() => report(w));
}
function areas() {
    const flat = r => ({x: r.x, y: r.y, w: r.width, h: r.height});
    callDBus(SVC, PATH, IFACE, "areas", JSON.stringify(workspace.screens.map(s => (
        {screen: flat(s.geometry), free: flat(workspace.clientArea(KWin.MaximizeArea, s, workspace.currentDesktop))}))));
}
const settle = new QTimer();  // a taskbar follows its screen a moment later
settle.singleShot = true; settle.interval = 400;
settle.timeout.connect(areas);
function hookDock(w) {
    if (!w.dock) return;
    w.frameGeometryChanged.connect(() => settle.start());
    settle.start();
}
workspace.windowList().forEach(hook);
workspace.windowAdded.connect(hook);
// The icon comes back just after the user clicked another window, and KWin focuses every new window: the
// first click or paste there was lost (Qt's "does not accept focus" isn't passed on by Wayland). The focus
// goes straight back. Only for a newly shown icon: a later click on it is left alone.
let last = null, fresh = null, freshAt = 0;
const isIcon = w => w.pid === P && w.caption === ICON;
if (workspace.activeWindow && !isIcon(workspace.activeWindow)) last = workspace.activeWindow;
workspace.windowAdded.connect(w => {
    if (!isIcon(w)) return;
    if (workspace.activeWindow === w) { if (last) workspace.activeWindow = last; }  // KWin focuses it before this signal
    else { fresh = w; freshAt = Date.now(); }  // ...or perhaps a moment after
});
workspace.windowRemoved.connect(w => { if (last === w) last = null; if (fresh === w) fresh = null; });
workspace.windowActivated.connect(w => {
    if (!w) return;
    if (!isIcon(w)) { last = w; return; }
    const back = w === fresh && Date.now() - freshAt < 300 && last;
    fresh = null;
    if (back) workspace.activeWindow = last;
});
workspace.windowList().forEach(hookDock);
workspace.windowAdded.connect(hookDock);
workspace.screensChanged.connect(() => settle.start());
workspace.virtualScreenGeometryChanged.connect(() => settle.start());
areas();
"""

_PLACE = r"""
const P = %(pid)d, C = %(caption)s, X = %(x)d, Y = %(y)d, ABOVE = %(above)d, ACTIVATE = %(activate)s;
// Every matching window, also ones that appear while this script is loaded: a window shown again is a
// new one for KWin, and the closing old one can still be listed under the same title.
function apply(w) {
    if (%(debug)s) console.log("vaultline-place", C, X, Y, "on", JSON.stringify(w.caption), w.pid, JSON.stringify(w.frameGeometry));
    if (w.pid !== P || w.caption !== C) return;
    if (X > -100000 && w.maximizeMode === 0 && !w.fullScreen) {
        const g = w.frameGeometry;
        w.frameGeometry = {x: X, y: Y, width: g.width, height: g.height};
    }
    if (ABOVE >= 0) w.keepAbove = ABOVE === 1;
    if (ACTIVATE) workspace.activeWindow = w;  // Wayland won't let the app raise itself over other apps
}
function track(w) {  // a new window may get its title only after KWin first sees it
    if (%(debug)s) console.log("vaultline-place added", JSON.stringify(w.caption), w.pid);
    if (w.pid !== P) return;
    if (w.caption === C) { apply(w); return; }
    const later = () => { if (w.caption === C) { w.captionChanged.disconnect(later); apply(w); } };
    w.captionChanged.connect(later);
}
workspace.windowList().forEach(w => apply(w));
workspace.windowAdded.connect(track);
"""

NO_POS = -1_000_000
DEBUG = "true" if os.environ.get("VAULTLINE_KWIN_DEBUG") else "false"  # scripts log to the journal (js: …)


def available() -> bool:
    if sys.platform != "linux" or QGuiApplication.platformName() != "wayland":
        return False
    if os.environ.get("VAULTLINE_NO_KWIN"):
        return False
    bus = QDBusConnection.sessionBus()
    if not bus.isConnected():
        return False
    reply = bus.interface().isServiceRegistered("org.kde.KWin")
    return bool(reply.value()) if hasattr(reply, "value") else bool(reply)


@ClassInfo({"D-Bus Interface": IFACE})
class _Receiver(QObject):
    def __init__(self, placer: "KWinPlacer"):
        super().__init__()
        self._placer = placer

    @Slot(str)
    def report(self, text: str) -> None:
        self._placer._reported(text)

    @Slot(str)
    def areas(self, text: str) -> None:
        self._placer._areas_reported(text)


class KWinPlacer(QObject):
    work_areas = Signal(list)  # [(screen, its part free of taskbars)], both QRect

    def __init__(self, parent: QObject | None = None):
        super().__init__(parent)
        self._bus = QDBusConnection.sessionBus()
        self._receiver = _Receiver(self)
        self._bus.registerObject(PATH, self._receiver, QDBusConnection.ExportAllSlots)
        self._kwin = QDBusInterface("org.kde.KWin", "/Scripting", "org.kde.kwin.Scripting", self._bus)
        self._dir = Path(tempfile.mkdtemp(prefix="vaultline-kwin-"))
        self._ids = itertools.count()
        self._prefix = f"vaultline-{os.getpid()}"
        self._widgets: dict[str, QWidget] = {}   # title -> widget
        self._known: dict[str, QPoint] = {}       # title -> position KWin and Qt agree on
        self._above: dict[str, int] = {}          # title -> keep above (1/0), re-applied on every show
        self._pending: dict[str, str] = {}        # title -> its loaded one-off script (a newer one replaces it)
        self._watch_name = f"{self._prefix}-watch"  # loaded by the first watch()

    # ---- public --------------------------------------------------------------
    def watch(self, widget: QWidget, title: str) -> None:
        """Place this window through KWin; it must keep this title (unique per window of the app).
        The app's own calls to move / setGeometry / restoreGeometry on it are routed through here."""
        widget.setWindowTitle(title)
        self._widgets[title] = widget
        if widget.testAttribute(Qt.WA_Moved):
            self._known[title] = widget.pos()

        def move(*args):
            QWidget.move(widget, *args)
            self._intend(title, widget)

        def set_geometry(*args):
            QWidget.setGeometry(widget, *args)
            self._intend(title, widget)

        def restore_geometry(data):
            ok = QWidget.restoreGeometry(widget, data)
            self._intend(title, widget)
            return ok

        widget.move, widget.setGeometry, widget.restoreGeometry = move, set_geometry, restore_geometry
        widget.installEventFilter(self)
        self._reload_watch()

    def set_keep_above(self, widget: QWidget, on: bool) -> None:
        title = self._title_of(widget)
        if title is not None:
            self._above[title] = 1 if on else 0
            self._place(title, None, self._above[title])

    def activate(self, widget: QWidget) -> None:
        """Bring the window to the front and give it focus (activateWindow() can't, on Wayland)."""
        title = self._title_of(widget)
        if title is not None:
            self._place(title, None, -1, activate=True)

    def shutdown(self) -> None:
        self._unload(self._watch_name)
        shutil.rmtree(self._dir, ignore_errors=True)

    # ---- Qt side -------------------------------------------------------------
    def _intend(self, title: str, widget: QWidget) -> None:
        """The app placed the window: KWin puts it there (now, or when it is next shown)."""
        if self._known.get(title) == widget.pos():
            return
        self._known[title] = widget.pos()
        if widget.isVisible():
            self._place(title, widget.pos(), -1)

    def eventFilter(self, obj, e) -> bool:  # noqa: N802
        t = e.type()
        if t not in (QEvent.Move, QEvent.Show) or not isinstance(obj, QWidget) or not obj.isWindow():
            return False
        title = self._title_of(obj)
        if title is None:
            return False
        known = self._known.get(title)
        if t == QEvent.Show:  # a new window for KWin (Wayland drops it on hide)
            if known is not None or title in self._above:
                self._place(title, known, self._above.get(title, -1))
        elif known is not None and obj.pos() != known:  # Qt moved it on its own (a screen change)
            QTimer.singleShot(0, lambda: obj.pos() != self._known.get(title) and QWidget.move(obj, self._known[title]))
        return False

    def _title_of(self, widget: QWidget) -> str | None:
        for title, w in self._widgets.items():
            if w is widget:
                return title
        return None

    def _reported(self, text: str) -> None:
        try:
            d = json.loads(text)
            widget = self._widgets.get(d["c"])
            pos = QPoint(round(d["x"]), round(d["y"]))
        except (ValueError, KeyError, TypeError):
            return
        if widget is None or not widget.isVisible():
            return
        self._known[d["c"]] = pos
        if widget.pos() != pos:
            QWidget.move(widget, pos)  # Qt learns where KWin has it

    def _areas_reported(self, text: str) -> None:
        def rect(r) -> QRect:
            return QRect(round(r["x"]), round(r["y"]), round(r["w"]), round(r["h"]))
        try:
            areas = [(rect(d["screen"]), rect(d["free"])) for d in json.loads(text)]
        except (ValueError, KeyError, TypeError):
            return
        self.work_areas.emit(areas)

    # ---- KWin side -----------------------------------------------------------
    def _place(self, title: str, pos: QPoint | None, above: int, activate: bool = False) -> None:
        """One script per window holds everything it needs (position and keep-above): a newer one
        replaces the older, so a keep-above change can't cancel a move still waiting for its window."""
        pos = pos if pos is not None else self._known.get(title)
        above = above if above >= 0 else self._above.get(title, -1)
        x, y = (pos.x(), pos.y()) if pos is not None else (NO_POS, NO_POS)
        name = f"{self._prefix}-{next(self._ids)}"
        old = self._pending.get(title)
        if old is not None:
            self._unload(old)  # its position is out of date: it must not place a window shown from now on
        self._pending[title] = name
        self._run(name, _PLACE % {"pid": os.getpid(), "caption": json.dumps(title), "x": x, "y": y,
                                  "above": above, "debug": DEBUG,
                                  "activate": "true" if activate else "false"})

    def _reload_watch(self) -> None:
        self._unload(self._watch_name)
        self._run(self._watch_name, self._watch_source(), unload_ms=None)

    def _watch_source(self) -> str:
        return _WATCH % {
            "pid": os.getpid(), "svc": json.dumps(self._bus.baseService()), "path": json.dumps(PATH),
            "iface": json.dumps(IFACE), "icon": json.dumps("Vaultline icon"),
            "names": json.dumps(sorted(self._widgets)), "gen": next(self._ids)}

    def _run(self, name: str, source: str, unload_ms: int | None = UNLOAD_MS) -> None:
        path = self._dir / f"{name}.js"
        path.write_text(source, encoding="utf-8")
        reply = self._kwin.call("loadScript", str(path), name)
        args = reply.arguments()
        if not args or not isinstance(args[0], int) or args[0] < 0:
            return
        # start() runs every loaded script not yet running. Not /Scripting/Script<id>.run(): KWin reuses
        # ids, and one may still name a script that is being unloaded, so the new one never ran.
        self._kwin.call("start")
        if unload_ms is not None:
            QTimer.singleShot(unload_ms, lambda: self._expire(name, path))

    def _expire(self, name: str, path: Path) -> None:
        self._unload(name)
        path.unlink(missing_ok=True)
        for title, pending in list(self._pending.items()):
            if pending == name:
                del self._pending[title]

    def _unload(self, name: str) -> None:
        self._kwin.call("unloadScript", name)

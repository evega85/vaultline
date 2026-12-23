"""Icon mode: Vaultline shrunk to a small round button that floats above other windows.

Click it and it grows into the quick-search bar (the compact window) right where it sits; drag
it anywhere (it
sticks to the nearest screen edge when let go); right-click for a menu. It never takes the
keyboard focus, so clicking it doesn't steal focus from the panel or other programs.

The icon is its own small frameless tool window (no taskbar button). Being frameless, it has no
Windows minimum window size, which a window with a frame (the main window) always has.
"""
from __future__ import annotations

import sys
import time

from PySide6.QtCore import QEvent, QPoint, QRect, QRectF, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QGuiApplication, QPainter, QPen
from PySide6.QtWidgets import QMenu, QWidget

from .. import icons, theme
from ..config import DATA_DIR
from .frameless import available as native_available

ICON_SIZE = 48      # logical px; the same height as the palette's bar
SNAP = 24           # dropped this close to an edge (or two: a corner), it sticks to it; else it stays put
EDGE_GAP = 6        # distance kept from a side or bottom edge it sticks to; the top is flush,
                    # like the bar it grows into
RADIUS = 8          # Windows 11's rounded window corner, as on the palette
DRAG_START = 4      # px the mouse must move before a press becomes a drag
SYS_MOVE_WAIT = 20.0  # s a compositor-driven drag may go without reporting a position before it counts as done
HEAL_MS = 5000      # while shown, check this often that the window still has the right size
HEAL_LOG = DATA_DIR / "icon.log"  # one line per repair: sizes and scale only
WM_DISPLAYCHANGE, WM_DPICHANGED = 0x007E, 0x02E0


def _window_size(hwnd: int) -> tuple[int, int] | None:
    """The window's real size in physical pixels (Windows), or None."""
    if sys.platform != "win32":
        return None
    try:
        import ctypes
        from ctypes import wintypes
        r = wintypes.RECT()
        if not ctypes.windll.user32.GetWindowRect(wintypes.HWND(hwnd), ctypes.byref(r)):
            return None
        return r.right - r.left, r.bottom - r.top
    except Exception:
        return None


def _set_window_size(hwnd: int, w: int, h: int) -> None:
    """Resize in physical pixels, keeping its place, order and focus (SWP_NOMOVE|NOZORDER|NOACTIVATE)."""
    try:
        import ctypes
        from ctypes import wintypes
        ctypes.windll.user32.SetWindowPos(wintypes.HWND(hwnd), None, 0, 0, w, h, 0x0002 | 0x0004 | 0x0010)
    except Exception:
        pass


def _log(line: str) -> None:
    try:
        HEAL_LOG.parent.mkdir(parents=True, exist_ok=True)
        if HEAL_LOG.exists() and HEAL_LOG.stat().st_size > 64 * 1024:
            HEAL_LOG.replace(HEAL_LOG.with_name(HEAL_LOG.name + ".1"))
        with open(HEAL_LOG, "a", encoding="utf-8") as fh:
            fh.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')}\t{line}\n")
    except OSError:
        pass


def snap_point(pos: QPoint, size: int, area: QRect, snap: int = SNAP, gap: int = EDGE_GAP) -> QPoint:
    """Where an icon dropped at `pos` (its top-left) ends up: kept inside `area`, and stuck to any
    edge it was let go within `snap` px of (`gap` px in from it; the top is flush). Elsewhere it
    stays where it was dropped (owner's request, 2026-11-29)."""
    lo_x, hi_x = area.left() + gap, area.right() - size + 1 - gap
    lo_y, hi_y = area.top(), area.bottom() - size + 1 - gap
    x = min(max(pos.x(), lo_x), hi_x)
    y = min(max(pos.y(), lo_y), hi_y)
    dist = {"left": x - lo_x, "right": hi_x - x, "top": y - lo_y, "bottom": hi_y - y}
    for edge, d in dist.items():
        if d < snap:
            if edge == "left" and dist["left"] <= dist["right"]:
                x = lo_x
            elif edge == "right" and dist["right"] < dist["left"]:
                x = hi_x
            elif edge == "top" and dist["top"] <= dist["bottom"]:
                y = lo_y
            elif edge == "bottom" and dist["bottom"] < dist["top"]:
                y = hi_y
    return QPoint(x, y)


def panel_position(icon: QRect, width: int, max_height: int, area: QRect, side: str = "right") -> QPoint:
    """Top-left of the panel, which grows out of the icon toward `side`: to the right, its top-left
    corner where the icon's is; to the left, its top-right corner where the icon's is. It opens the
    other way when there's no room on that side, and is kept inside `area` (the icon's own screen)
    even when the panel grows to its full height."""
    right, left = icon.left(), icon.right() + 1 - width
    fits_right, fits_left = area.right() - right + 1 >= width, left >= area.left()
    if side == "left":
        x = left if fits_left or not fits_right else right
    else:
        x = right if fits_right or not fits_left else left
    x = min(max(x, area.left()), area.right() - width + 1)
    y = min(icon.top(), area.bottom() - max_height + 1)
    return QPoint(x, max(y, area.top()))


_work_areas: list[tuple[QRect, QRect]] = []  # (screen, its part free of taskbars), see set_work_areas


def set_work_areas(areas: list[tuple[QRect, QRect]]) -> None:
    """What the desktop says is free of taskbars. Wayland doesn't tell Qt, whose availableGeometry() is
    the whole screen there: after a zoom change the icon went under the taskbar (owner's report, 2026-12-22)."""
    _work_areas[:] = areas


def screen_area(rect: QRect) -> QRect:
    """Work area of the screen holding the middle of `rect` (or the primary screen)."""
    screen = QGuiApplication.screenAt(rect.center()) or QGuiApplication.primaryScreen()
    for whole, free in _work_areas:
        if whole == screen.geometry():  # not one from before a change of zoom or resolution
            return free
    return screen.availableGeometry()


class FloatingIcon(QWidget):
    clicked = Signal()
    moved = Signal(QPoint)       # dropped somewhere (top-left, after snapping)
    open_full = Signal()
    open_compact = Signal()
    lock_requested = Signal()
    settings_requested = Signal()

    def __init__(self):
        flags = (Qt.Tool | Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint
                 | Qt.WindowDoesNotAcceptFocus | Qt.NoDropShadowWindowHint)
        if QGuiApplication.platformName() == "xcb":
            # Linux X11 / XWayland: unmanaged by the window manager, as a menu is. Otherwise COSMIC ignores
            # move() (no dragging), tiles or maximises it at a screen edge, and lets windows cover it.
            flags |= Qt.X11BypassWindowManagerHint
        super().__init__(None, flags)
        # On Windows 11 the tile gets the palette's own rounded corners and thin border from
        # Windows (DWM); elsewhere it paints them itself on a see-through window.
        self._native = native_available()
        if not self._native:
            self.setAttribute(Qt.WA_TranslucentBackground)
        self.setAttribute(Qt.WA_ShowWithoutActivating)
        self.setFixedSize(ICON_SIZE, ICON_SIZE)
        self.setWindowTitle("Vaultline")
        self.setToolTip("Vaultline: click to search, drag to move, right-click for more")
        self.locked = True
        self.unlocked_vault = False  # True when "Lock" makes sense in the menu
        self._press: QPoint | None = None
        self._grab = QPoint()
        self._dragging = False
        self._sys_moving = False  # the window manager is moving it (startSystemMove, Linux)
        self._sys_moved = False   # ...and has reported a new position since (KWin reports only at the end)
        self._sys_since = 0.0
        self._sys_move_done = QTimer(self, singleShot=True, interval=400)
        self._sys_move_done.timeout.connect(self._finish_system_move)
        self._hover = False
        self._home: QPoint | None = None  # where the user put it (place / drop), see go_home
        self._fallback = QPoint()
        # Screens with different scaling (or waking up) can leave the window at its old physical size
        # with the tile drawn too big and the rest black: check and repair (owner's report, 2026-11-30).
        self._heal_timer = QTimer(self, interval=HEAL_MS)
        self._heal_timer.timeout.connect(self.heal)

    # ---- screen scaling ------------------------------------------------------------
    def heal(self, why: str = "check") -> bool:
        """Make the window's physical size match ICON_SIZE at its screen's scaling, then redraw.
        True when it had to be resized."""
        if not self.isVisible():
            return False
        self.setFixedSize(ICON_SIZE, ICON_SIZE)
        fixed = False
        size = _window_size(int(self.winId()))
        if size is not None:
            dpr = self.devicePixelRatioF()
            want = round(ICON_SIZE * dpr)
            if abs(size[0] - want) > 1 or abs(size[1] - want) > 1:
                _set_window_size(int(self.winId()), want, want)
                _log(f"{why}: {size[0]}x{size[1]} -> {want}x{want} at {dpr:g}x")
                fixed = True
        self.go_home(why)
        self.update()
        return fixed

    def _home_point(self) -> QPoint | None:
        if self._home is None:
            return None
        pos = self._home
        target = pos if QGuiApplication.screenAt(pos + QPoint(ICON_SIZE // 2, ICON_SIZE // 2)) else self._fallback
        return snap_point(target, ICON_SIZE, screen_area(QRect(target, self.size())))

    def go_home(self, why: str = "check") -> bool:
        """Back to where the user put it. Windows moves windows around when a screen sleeps, wakes or
        changes scaling, and the icon drifted and stayed there (owner's report, 2026-11-30). Not while
        it's being pressed or dragged; a couple of pixels of scaling rounding is left alone."""
        if self._press is not None or self._sys_moving or not self.isVisible():
            return False
        target = self._home_point()
        if target is None or (self.pos() - target).manhattanLength() <= 2:
            return False
        _log(f"{why}: moved back {self.pos().x()},{self.pos().y()} -> {target.x()},{target.y()}")
        self.move(target)
        return True

    def _heal_soon(self, why: str) -> None:
        QTimer.singleShot(250, lambda: self.heal(why))  # after Qt has finished its own move/rescale

    def event(self, e) -> bool:
        t = e.type()
        if t in (getattr(QEvent, "DevicePixelRatioChange", None), QEvent.ScreenChangeInternal):
            self._heal_soon("scale" if t != QEvent.ScreenChangeInternal else "screen")
        return super().event(e)

    def nativeEvent(self, kind, message):  # noqa: N802
        if sys.platform == "win32" and kind == b"windows_generic_MSG":
            try:
                import ctypes
                from ctypes import wintypes
                msg = wintypes.MSG.from_address(int(message))
                if msg.message in (WM_DPICHANGED, WM_DISPLAYCHANGE):
                    self._heal_soon("dpi" if msg.message == WM_DPICHANGED else "display")
            except Exception:
                pass
        return super().nativeEvent(kind, message)

    def hideEvent(self, e) -> None:  # noqa: N802
        self._heal_timer.stop()
        super().hideEvent(e)

    # ---- state -----------------------------------------------------------------
    def set_locked(self, locked: bool) -> None:
        if locked != self.locked:
            self.locked = locked
            self.update()

    def place(self, pos: QPoint | None, fallback: QPoint) -> None:
        """Put the icon at a remembered spot, or `fallback` when that spot is on no screen now (it goes
        back to the spot when that screen returns: go_home)."""
        self._home, self._fallback = (pos if pos is not None else fallback), fallback
        self.move(self._home_point())

    # ---- drawing -----------------------------------------------------------------
    def showEvent(self, e) -> None:  # noqa: N802
        super().showEvent(e)
        self._heal_timer.start()
        self._heal_soon("show")
        if self._native:
            try:
                import ctypes
                pref = ctypes.c_int(2)  # DWMWCP_ROUND, as the main window
                ctypes.windll.dwmapi.DwmSetWindowAttribute(ctypes.c_void_p(int(self.winId())), 33,
                                                           ctypes.byref(pref), 4)
            except Exception:
                pass

    def paintEvent(self, _e) -> None:  # noqa: N802
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        bg = QColor(theme.HOVER if self._hover else theme.BG)
        if self._native:
            p.fillRect(self.rect(), bg)
        else:
            p.setPen(QPen(QColor(theme.BORDER_STRONG), 1))
            p.setBrush(bg)
            p.drawRoundedRect(QRectF(0.5, 0.5, ICON_SIZE - 1, ICON_SIZE - 1), RADIUS, RADIUS)
        logo = 28
        pm = icons.logo_pixmap(logo * 3)
        pm.setDevicePixelRatio(3)
        off = (ICON_SIZE - logo) / 2
        if self.locked:
            p.setOpacity(0.5)
        p.drawPixmap(QRectF(off, off, logo, logo), pm, QRectF(pm.rect()))
        p.setOpacity(1)
        if self.locked:  # small padlock badge on the logo's corner
            b = QRectF(off + logo - 11, off + logo - 11, 15, 15)
            p.setPen(QPen(bg, 2))
            p.setBrush(QColor(theme.WARN))
            p.drawEllipse(b)
            p.setPen(QPen(QColor(theme.BG), 1.3))
            p.setBrush(Qt.NoBrush)
            p.drawArc(QRectF(b.x() + 5, b.y() + 3, 5, 5.5), 0, 180 * 16)
            p.setPen(Qt.NoPen)
            p.setBrush(QColor(theme.BG))
            p.drawRoundedRect(QRectF(b.x() + 4, b.y() + 6, 7, 5.5), 1, 1)
        p.end()

    def enterEvent(self, _e) -> None:  # noqa: N802
        self._hover = True
        self.heal("hover")  # about to be clicked: make sure it's whole

    def leaveEvent(self, _e) -> None:  # noqa: N802
        self._hover = False
        self.update()

    # ---- mouse: click, drag, menu ----------------------------------------------------
    def mousePressEvent(self, e) -> None:  # noqa: N802
        if e.button() == Qt.LeftButton:
            self._press = e.globalPosition().toPoint()
            self._grab = self._press - self.pos()
            self._dragging = False

    def mouseMoveEvent(self, e) -> None:  # noqa: N802
        if self._press is None:
            return
        now = e.globalPosition().toPoint()
        if not self._dragging and (now - self._press).manhattanLength() >= DRAG_START:
            self._dragging = True
            if QGuiApplication.platformName() == "wayland" and self._start_system_move():
                return
        if self._dragging:
            target = now - self._grab
            top = screen_area(QRect(target, self.size())).top()
            if target.y() < top + SNAP:  # sticks to the top while dragged, as the bar does
                target.setY(top)
            self.move(target)

    def _start_system_move(self) -> bool:
        """Let the compositor drag the icon: native Wayland ignores a window moving itself (move() does
        nothing), so the drag below can't work there. Under X11 the icon bypasses the window manager instead."""
        handle = self.windowHandle()
        if handle is None or not handle.startSystemMove():
            return False
        self._press = None
        self._dragging = False
        self._sys_moving = True
        self._sys_moved = False
        self._sys_since = time.monotonic()
        self._sys_move_done.start()
        return True

    def moveEvent(self, e) -> None:  # noqa: N802
        super().moveEvent(e)
        if self._sys_moving:
            self._sys_moved = True
            self._sys_move_done.start()  # finished once it has stopped moving for a moment

    def _finish_system_move(self) -> None:
        if not self._sys_moving:
            return
        if QGuiApplication.mouseButtons() & Qt.LeftButton:
            self._sys_move_done.start()  # still held: the user is pausing mid-drag
            return
        if not self._sys_moved and time.monotonic() - self._sys_since < SYS_MOVE_WAIT:
            self._sys_move_done.start()  # no position yet: the compositor may still be dragging it
            return
        self._sys_moving = False
        self.move(snap_point(self.pos(), ICON_SIZE, screen_area(self.frameGeometry())))
        self._home = self.pos()
        self.moved.emit(self.pos())

    def mouseReleaseEvent(self, e) -> None:  # noqa: N802
        if e.button() != Qt.LeftButton or self._press is None:
            return
        self._press = None
        if self._dragging:
            self._dragging = False
            self.move(snap_point(self.pos(), ICON_SIZE, screen_area(self.frameGeometry())))
            self._home = self.pos()
            self.moved.emit(self.pos())
        else:
            self.clicked.emit()

    def contextMenuEvent(self, e) -> None:  # noqa: N802
        self.menu().exec(e.globalPos())

    def menu(self) -> QMenu:
        m = QMenu(self)
        m.addAction("Search", self.clicked.emit)
        m.addSeparator()
        m.addAction("Open full window\tCtrl+M", self.open_full.emit)
        m.addAction("Open compact window", self.open_compact.emit)
        if self.unlocked_vault:
            m.addSeparator()
            m.addAction("Settings…", self.settings_requested.emit)
            m.addAction("Lock", self.lock_requested.emit)
        return m

"""Our own title bar on Linux (Wayland or X11): the window is frameless, as on Windows.

The same interface as frameless.NativeFrame, done with Qt instead of Windows messages:
- the title bar's empty space moves the window (the window manager drags it: startSystemMove) and a
  double-click maximises it;
- the edges resize it. The right and bottom edges are resized here, so the window can pick its
  height while its width is dragged and, like on Windows, a compact palette pulled well past its
  minimum width shrinks to the floating icon. The left and top edges are left to the window manager
  (startSystemResize): native Wayland can't move a window from the app, which those edges need.
"""
from __future__ import annotations

import sys

from PySide6.QtCore import QEvent, QObject, QPoint, Qt
from PySide6.QtGui import QCursor, QGuiApplication
from PySide6.QtWidgets import QApplication, QWidget

EDGE = 6        # px of the window's border that resize it
DRAG_START = 4  # px the mouse moves on the title bar before the window follows

# Windows WMSZ_* edge codes, which the window's sizing_height callback expects
LEFT, RIGHT, TOP, TOPLEFT, TOPRIGHT, BOTTOM, BOTTOMLEFT, BOTTOMRIGHT = range(1, 9)
_CODES = {
    (True, False, False, False): LEFT, (False, True, False, False): RIGHT,
    (False, False, True, False): TOP, (False, False, False, True): BOTTOM,
    (True, False, True, False): TOPLEFT, (False, True, True, False): TOPRIGHT,
    (True, False, False, True): BOTTOMLEFT, (False, True, False, True): BOTTOMRIGHT,
}
_CURSORS = {LEFT: Qt.SizeHorCursor, RIGHT: Qt.SizeHorCursor, TOP: Qt.SizeVerCursor, BOTTOM: Qt.SizeVerCursor,
            TOPLEFT: Qt.SizeFDiagCursor, BOTTOMRIGHT: Qt.SizeFDiagCursor,
            TOPRIGHT: Qt.SizeBDiagCursor, BOTTOMLEFT: Qt.SizeBDiagCursor}
_QT_EDGES = {LEFT: Qt.LeftEdge, RIGHT: Qt.RightEdge, TOP: Qt.TopEdge, BOTTOM: Qt.BottomEdge,
             TOPLEFT: Qt.TopEdge | Qt.LeftEdge, TOPRIGHT: Qt.TopEdge | Qt.RightEdge,
             BOTTOMLEFT: Qt.BottomEdge | Qt.LeftEdge, BOTTOMRIGHT: Qt.BottomEdge | Qt.RightEdge}
_OWN = (RIGHT, BOTTOM, BOTTOMRIGHT)  # resized here; the rest by the window manager

_MOUSE = (QEvent.MouseMove, QEvent.MouseButtonPress, QEvent.MouseButtonRelease, QEvent.MouseButtonDblClick)


def available() -> bool:
    return sys.platform.startswith("linux") and QGuiApplication.platformName() in ("wayland", "xcb")


class LinuxFrame(QObject):
    def __init__(self, window: QWidget, hit, max_button=None, sizing_height=None, vertical_resize=None):
        super().__init__(window)
        self.window = window
        self.hit = hit
        self.max_button = max_button
        self.sizing_height = sizing_height
        self.vertical_resize = vertical_resize
        self.size_move_started = None
        self.maximizable = True
        self.snap_to_top = False      # done by KWin (the vaultline-snap-top script) on Linux
        self.bottom_resize = False
        self.enabled = available()
        self.wanted_width = None
        self.sizing = False
        self.placer = None            # kwin_place.KWinPlacer on KDE Wayland: keep-above goes through it
        self._resize = None           # (edge, start global pos, start width, start height) while resizing here
        self._caption_press: QPoint | None = None
        self._cursor_on = False
        self._last = None             # the mouse event already handled (the app filter sees it per widget)
        if self.enabled:
            QApplication.instance().installEventFilter(self)

    # ---- the NativeFrame interface ------------------------------------------------
    def apply_styles(self) -> None:
        pass

    def set_maximizable(self, on: bool) -> None:
        self.maximizable = on

    def is_maximized(self) -> bool:
        return self.window.isMaximized()

    def toggle_maximize(self) -> None:
        if self.window.isMaximized():
            self.window.showNormal()
        else:
            self.window.showMaximized()

    def minimize(self) -> None:
        self.window.showMinimized()

    def set_topmost(self, on: bool) -> bool:
        if self.placer is None:
            return False  # Qt's flag
        self.placer.set_keep_above(self.window, on)
        return True

    def handle(self, event_type, message):
        return None

    def end_drag(self) -> None:
        """Stop a resize the user is still dragging (the palette just shrank to the icon)."""
        self._resize = None
        self.sizing = False
        self.wanted_width = None
        self._set_cursor(None)

    # ---- mouse ------------------------------------------------------------------------
    def _edge_at(self, pos: QPoint) -> int | None:
        w = self.window
        if w.isMaximized() or w.isFullScreen():
            return None
        r = w.rect()
        left, right = pos.x() < EDGE, pos.x() >= r.width() - EDGE
        top, bottom = pos.y() < EDGE, pos.y() >= r.height() - EDGE
        vertical = self.vertical_resize() if self.vertical_resize is not None else True
        if not vertical:
            top = False
            bottom = bottom and self.bottom_resize
        return _CODES.get((left, right, top, bottom))

    def _set_cursor(self, edge: int | None) -> None:
        if edge is not None:
            shape = _CURSORS[edge]
            if self._cursor_on:
                QApplication.changeOverrideCursor(QCursor(shape))
            else:
                QApplication.setOverrideCursor(QCursor(shape))
                self._cursor_on = True
        elif self._cursor_on:
            QApplication.restoreOverrideCursor()
            self._cursor_on = False

    def _started(self) -> None:
        if self.size_move_started is not None:
            self.size_move_started()

    def eventFilter(self, obj, e) -> bool:  # noqa: N802
        t = e.type()
        if t == QEvent.Leave and obj is self.window and self._resize is None:
            self._set_cursor(None)
            return False
        if t not in _MOUSE or not isinstance(obj, QWidget) or obj.window() is not self.window:
            return False
        key = (int(t), e.timestamp(), e.globalPosition().toPoint().x(), e.globalPosition().toPoint().y())
        if key == self._last:  # the same event bubbling up to a parent widget
            return False
        self._last = key
        pos = obj.mapTo(self.window, e.position().toPoint())
        gpos = e.globalPosition().toPoint()

        if self._resize is not None:
            if t == QEvent.MouseMove:
                self._resize_to(gpos)
                return True
            if t == QEvent.MouseButtonRelease:
                self.end_drag()
                return True
            return True

        if t == QEvent.MouseMove:
            if self.sizing and not (e.buttons() & Qt.LeftButton):
                self.sizing = False  # a window-manager move or resize has ended
            if self._caption_press is not None:
                if (gpos - self._caption_press).manhattanLength() >= DRAG_START:
                    self._caption_press = None
                    handle = self.window.windowHandle()
                    if handle is not None and handle.startSystemMove():
                        self.sizing = True
                        self._started()
                return True
            if not e.buttons():
                self._set_cursor(self._edge_at(pos))
            return False

        if t == QEvent.MouseButtonRelease:
            if self._caption_press is not None:
                self._caption_press = None
                return True
            return False

        if e.button() != Qt.LeftButton:
            return False
        edge = self._edge_at(pos)
        if t == QEvent.MouseButtonDblClick:
            if edge is None and self.hit(pos) == "caption" and self.maximizable:
                self.toggle_maximize()
                return True
            return edge is not None
        # press
        if edge is not None:
            self._started()
            if edge in _OWN:
                self._resize = (edge, gpos, self.window.width(), self.window.height())
                self.sizing = True
            else:
                handle = self.window.windowHandle()
                if handle is not None and handle.startSystemResize(_QT_EDGES[edge]):
                    self.sizing = True
            return True
        if self.hit(pos) == "caption":
            self._caption_press = gpos
            return True
        return False

    def _resize_to(self, gpos: QPoint) -> None:
        edge, start, w0, h0 = self._resize
        d = gpos - start
        side = edge in (RIGHT, BOTTOMRIGHT)
        down = edge in (BOTTOM, BOTTOMRIGHT)
        w = w0 + d.x() if side else w0
        h = h0 + d.y() if down else h0
        self.wanted_width = w if side else None
        minw = self.window.minimumWidth()
        want = self.sizing_height(max(w, minw), h, edge) if self.sizing_height is not None else None
        if self._resize is None:  # pulled past the minimum: the window is becoming the icon
            return
        if want is None:
            nw, nh = max(w, minw), (h if down else self.window.height())
        elif isinstance(want, tuple):
            nw, nh = want
        else:
            nw, nh = max(w, minw), want
        self.window.resize(round(nw), round(nh))

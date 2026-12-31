"""Mac touches for our own windows (Qt can't do these). Nothing happens elsewhere."""
from __future__ import annotations

import ctypes
import sys

AppKit = None
if sys.platform == "darwin":
    try:
        import AppKit
    except ImportError:  # running from source without pyobjc
        pass


def _native(widget) -> bool:
    """Only real Cocoa windows have an NSView behind winId() (not the offscreen platform in tests)."""
    from PySide6.QtGui import QGuiApplication
    return AppKit is not None and QGuiApplication.platformName() == "cocoa"


def float_on_all_spaces(widget) -> bool:
    """Let a Qt window appear on every desktop, including over other apps' full-screen windows."""
    if not _native(widget):
        return False
    try:
        import objc
        view = objc.objc_object(c_void_p=ctypes.c_void_p(int(widget.winId())))
        win = view.window()
        if win is None:
            return False
        win.setCollectionBehavior_(
            AppKit.NSWindowCollectionBehaviorCanJoinAllSpaces
            | AppKit.NSWindowCollectionBehaviorFullScreenAuxiliary
            | AppKit.NSWindowCollectionBehaviorStationary
            | AppKit.NSWindowCollectionBehaviorIgnoresCycle)
        win.setLevel_(AppKit.NSStatusWindowLevel)
        win.setHidesOnDeactivate_(False)
        return True
    except Exception:
        return False


def hide_title_text(widget) -> bool:
    """Keep the window's title for Mission Control and the Window menu, but don't draw it: the
    sidebar runs up behind the traffic lights instead."""
    if not _native(widget):
        return False
    try:
        import objc
        view = objc.objc_object(c_void_p=ctypes.c_void_p(int(widget.winId())))
        win = view.window()
        if win is None:
            return False
        win.setTitleVisibility_(AppKit.NSWindowTitleHidden)
        win.setTitlebarAppearsTransparent_(True)
        return True
    except Exception:
        return False

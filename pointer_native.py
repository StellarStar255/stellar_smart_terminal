"""Best-effort window metadata only. Never request screen recording or input access."""
from dataclasses import dataclass
import os

from PyQt6.QtCore import QRectF
from PyQt6.QtGui import QGuiApplication


@dataclass(frozen=True)
class Cover:
    pid: int
    window: int
    name: str
    can_hide: bool


def _mac_cover(rows, target, point, hit=None):
    # WindowServer and Qt use desktop points, including negative display origins.
    candidate = None
    for row in rows:
        number = row['kCGWindowNumber']
        if number == target:
            return candidate
        if hit is not None and number != hit:
            continue
        if candidate or row.get('kCGWindowAlpha', 1) <= 0:
            continue
        b = row['kCGWindowBounds']
        if not QRectF(b['X'], b['Y'], b['Width'], b['Height']).contains(point.toPointF()):
            continue
        pid = row['kCGWindowOwnerPID']
        layer = row['kCGWindowLayer']
        name = row.get('kCGWindowOwnerName')
        # Mission Control can leave a full-screen Dock surface above all apps.
        if pid <= 1 or not name or name in ('Dock', 'Window Server', 'WindowManager', 'SystemUIServer'):
            continue
        if pid == os.getpid() or layer == 0:
            return None
        if not 0 < layer < 20:
            continue
        candidate = Cover(pid, number, name, False)
    return None


def _mac(window, points):
    import objc
    import Quartz as cg
    from AppKit import NSRunningApplication, NSApplicationActivationPolicyRegular, NSScreen, NSWindow

    native = objc.objc_object(c_void_p=int(window.winId())).window()
    rows = cg.CGWindowListCopyWindowInfo(
        cg.kCGWindowListOptionOnScreenOnly | cg.kCGWindowListExcludeDesktopElements, 0)
    if not rows or native is None:
        raise RuntimeError('Window list unavailable')
    # AppKit uses the bottom-left of the primary display, even for points on
    # a secondary display. WindowServer bounds alone include click-through tools.
    height = NSScreen.screens()[0].frame().size.height
    target = native.windowNumber()
    for point in points:
        hit = NSWindow.windowNumberAtPoint_belowWindowWithWindowNumber_(
            (point.x(), height - point.y()), 0)
        if hit == target:
            continue
        if hit <= 0:
            raise RuntimeError('No window hit information')
        cover = _mac_cover(rows, target, point, hit)
        if cover:
            app = NSRunningApplication.runningApplicationWithProcessIdentifier_(cover.pid)
            if app and not app.isTerminated():
                regular = app.activationPolicy() == NSApplicationActivationPolicyRegular
                return Cover(cover.pid, cover.window, cover.name, regular), point
    return None, None


def _native_point(point):
    screen = QGuiApplication.screenAt(point)
    if screen is None:
        raise ValueError('Display changed')
    origin = screen.geometry().topLeft()
    return origin + (point - origin) * screen.devicePixelRatio()


def _windows(points):
    import ctypes as c
    from ctypes import wintypes as wt

    user = c.WinDLL('user32')
    user.WindowFromPoint.argtypes = [wt.POINT]
    user.WindowFromPoint.restype = wt.HWND
    user.GetAncestor.argtypes = [wt.HWND, wt.UINT]
    user.GetAncestor.restype = wt.HWND
    user.GetWindowThreadProcessId.argtypes = [wt.HWND, c.POINTER(wt.DWORD)]
    user.GetWindowLongW.argtypes = [wt.HWND, c.c_int]
    user.GetClassNameW.argtypes = [wt.HWND, wt.LPWSTR, c.c_int]
    for point in points:
        pos = _native_point(point)
        hwnd = user.GetAncestor(user.WindowFromPoint(wt.POINT(pos.x(), pos.y())), 2)
        pid = wt.DWORD()
        user.GetWindowThreadProcessId(hwnd, c.byref(pid))
        if not hwnd or pid.value in (0, os.getpid()):
            continue
        flags = user.GetWindowLongW(hwnd, -20)  # GWL_EXSTYLE
        if not flags & 8 or flags & 0x20:  # topmost, not WS_EX_TRANSPARENT
            continue
        kind = c.create_unicode_buffer(256)
        user.GetClassNameW(hwnd, kind, len(kind))
        if kind.value in ('Shell_TrayWnd', 'Shell_SecondaryTrayWnd', 'Progman', 'WorkerW', '#32768', 'tooltips_class32'):
            continue
        name = f"PID {pid.value}"
        kernel = c.WinDLL('kernel32')
        kernel.OpenProcess.restype = wt.HANDLE
        handle = kernel.OpenProcess(0x1000, False, pid.value)
        if handle:
            try:
                buf, size = c.create_unicode_buffer(1024), wt.DWORD(1024)
                if kernel.QueryFullProcessImageNameW(wt.HANDLE(handle), 0, buf, c.byref(size)):
                    name = os.path.basename(buf.value)
            finally:
                kernel.CloseHandle(wt.HANDLE(handle))
        return Cover(pid.value, hwnd, name, bool(user.GetWindowLongW(hwnd, -16) & 0x20000)), point
    return None, None


def _x11(points, minimize=None):
    from Xlib import X, Xatom, display, protocol
    from Xlib.Xutil import IconicState

    d = display.Display()
    try:
        root = d.screen().root
        if not root.get_full_property(d.intern_atom('_NET_SUPPORTING_WM_CHECK'), Xatom.WINDOW):
            raise RuntimeError('No EWMH window manager')
        # Translate the original desktop point even after the user moves
        # the cursor to the confirmation button.
        for point in points:
            pos = _native_point(point)
            node = root.translate_coords(root, pos.x(), pos.y()).child
            for _ in range(6):
                if not node:
                    break
                pid = node.get_full_property(d.intern_atom('_NET_WM_PID'), Xatom.CARDINAL)
                if pid and len(pid.value):
                    pid = int(pid.value[0])
                    state = node.get_full_property(d.intern_atom('_NET_WM_STATE'), Xatom.ATOM)
                    if (pid <= 1 or pid == os.getpid() or not state
                            or d.intern_atom('_NET_WM_STATE_ABOVE') not in state.value):
                        break
                    kind = node.get_full_property(d.intern_atom('_NET_WM_WINDOW_TYPE'), Xatom.ATOM)
                    if kind and d.intern_atom('_NET_WM_WINDOW_TYPE_NORMAL') not in kind.value:
                        break
                    name = (node.get_wm_class() or ('',))[-1] or f'PID {pid}'
                    cover = Cover(pid, node.id, name, True)
                    if minimize == cover:
                        event = protocol.event.ClientMessage(window=node, client_type=d.intern_atom('WM_CHANGE_STATE'),
                                                             data=(32, [IconicState, 0, 0, 0, 0]))
                        root.send_event(event, event_mask=X.SubstructureRedirectMask | X.SubstructureNotifyMask)
                        d.sync()
                    return cover, point
                node = node.translate_coords(root, pos.x(), pos.y()).child
        return None, None
    finally:
        d.close()


def probe(window, points):
    platform = QGuiApplication.platformName()
    if platform == 'cocoa':
        return _mac(window, points)
    if platform == 'windows':
        return _windows(points)
    if platform == 'xcb' and not os.environ.get('WAYLAND_DISPLAY'):
        return _x11(points)
    raise RuntimeError('Window inspection unavailable')


def hide_cover(window, point, expected):
    if (not expected.can_hide or expected.pid <= 1 or expected.pid == os.getpid()
            or not window.isVisible() or not window.rect().contains(window.mapFromGlobal(point))):
        return False
    platform = QGuiApplication.platformName()
    if platform == 'xcb':
        return _x11([point], minimize=expected)[0] == expected
    if probe(window, [point])[0] != expected:
        return False
    if platform == 'cocoa':
        from AppKit import NSRunningApplication
        app = NSRunningApplication.runningApplicationWithProcessIdentifier_(expected.pid)
        if not app or app.isTerminated():
            return False
        app.hide()  # AppKit may report failure until the transition finishes.
        return True
    if platform == 'windows':
        import ctypes as c
        return bool(c.WinDLL('user32').ShowWindowAsync(c.c_void_p(expected.window), 6))
    return False


def press_count():
    """Quartz counts presses. Other backends can only sample a held button."""
    platform = QGuiApplication.platformName()
    if platform == 'cocoa':
        import Quartz as cg
        return cg.CGEventSourceCounterForEventType(cg.kCGEventSourceStateCombinedSessionState,
                                                   cg.kCGEventLeftMouseDown)
    if platform == 'windows':
        import ctypes
        # A short press may already be over between samples. The transition
        # bit is best effort and can be consumed by another application.
        return bool(ctypes.windll.user32.GetAsyncKeyState(1) & 0x8001)
    if platform == 'xcb' and not os.environ.get('WAYLAND_DISPLAY'):
        return _x_button_down()
    raise RuntimeError('Cannot query button state')


_x_display = None


def _x_button_down():
    global _x_display
    from Xlib import X, display
    if _x_display is None:
        _x_display = display.Display()
    try:
        return bool(_x_display.screen().root.query_pointer().mask & X.Button1Mask)
    except Exception:
        _x_display = None
        raise


def hidden(cover):
    platform = QGuiApplication.platformName()
    if platform == 'cocoa':
        from AppKit import NSRunningApplication
        app = NSRunningApplication.runningApplicationWithProcessIdentifier_(cover.pid)
        return bool(app and app.isHidden())
    if platform == 'windows':
        import ctypes as c
        return bool(c.WinDLL('user32').IsIconic(c.c_void_p(cover.window)))
    if platform == 'xcb':
        from Xlib import X, display
        d = display.Display()
        try:
            node = d.create_resource_object('window', cover.window)
            return node.get_attributes().map_state != X.IsViewable
        finally:
            d.close()
    return False

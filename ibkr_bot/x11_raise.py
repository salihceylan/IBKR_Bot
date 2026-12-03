"""Best-effort X11 helper to unminimize and raise the IBKR Gateway window.

Pure stdlib + ctypes against libX11.so.6 (ZERO numpy/pandas imports).
Always fail-open: returns False on non-X11 environments or errors without raising.
"""

from __future__ import annotations

import ctypes
import re
import subprocess
from typing import Iterable


_WINDOW_LINE_RE = re.compile(r'^\s*(0x[0-9a-fA-F]+)\s+"([^"]*)"')

_CLIENT_MESSAGE = 33
_SUBSTRUCTURE_NOTIFY_MASK = 1 << 19
_SUBSTRUCTURE_REDIRECT_MASK = 1 << 20


class _XClientMessageData(ctypes.Union):
    _fields_ = [("b", ctypes.c_char * 20), ("s", ctypes.c_short * 10), ("l", ctypes.c_long * 5)]


class _XClientMessageEvent(ctypes.Structure):
    _fields_ = [
        ("type", ctypes.c_int),
        ("serial", ctypes.c_ulong),
        ("send_event", ctypes.c_int),
        ("display", ctypes.c_void_p),
        ("window", ctypes.c_ulong),
        ("message_type", ctypes.c_ulong),
        ("format", ctypes.c_int),
        ("data", _XClientMessageData),
    ]


class _XEvent(ctypes.Union):
    _fields_ = [("xclient", _XClientMessageEvent), ("pad", ctypes.c_long * 24)]


def _parse_matching_window_ids(xwininfo_output: str, needles: Iterable[str]) -> list[int]:
    lowered_needles = [n.lower() for n in needles if n]
    for needle in lowered_needles:
        matches: list[int] = []
        for line in (xwininfo_output or "").splitlines():
            m = _WINDOW_LINE_RE.match(line)
            if not m:
                continue
            wid_hex, title = m.group(1), m.group(2)
            if needle in title.lower():
                try:
                    matches.append(int(wid_hex, 16))
                except ValueError:
                    continue
        if matches:
            return matches
    return []


def raise_ibkr_gateway_window(
    display: str = ":99",
    title_substring: str = "IBKR Gateway",
    timeout: float = 3.0,
) -> bool:
    """Restore (unminimize) and raise matching IBKR Gateway X11 window(s) if present."""
    try:
        proc = subprocess.run(
            ["xwininfo", "-display", display, "-root", "-tree"],
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
        if proc.returncode != 0 or not proc.stdout:
            return False

        wids = _parse_matching_window_ids(
            proc.stdout,
            (title_substring, "Interactive Brokers", "Gateway"),
        )
        if not wids:
            return False

        x11 = ctypes.CDLL("libX11.so.6")
        x11.XOpenDisplay.argtypes = [ctypes.c_char_p]
        x11.XOpenDisplay.restype = ctypes.c_void_p
        x11.XCloseDisplay.argtypes = [ctypes.c_void_p]
        x11.XCloseDisplay.restype = ctypes.c_int
        x11.XDefaultRootWindow.argtypes = [ctypes.c_void_p]
        x11.XDefaultRootWindow.restype = ctypes.c_ulong
        x11.XInternAtom.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_int]
        x11.XInternAtom.restype = ctypes.c_ulong
        x11.XMapRaised.argtypes = [ctypes.c_void_p, ctypes.c_ulong]
        x11.XMapRaised.restype = ctypes.c_int
        x11.XSendEvent.argtypes = [
            ctypes.c_void_p,
            ctypes.c_ulong,
            ctypes.c_int,
            ctypes.c_long,
            ctypes.POINTER(_XEvent),
        ]
        x11.XSendEvent.restype = ctypes.c_int
        x11.XFlush.argtypes = [ctypes.c_void_p]
        x11.XFlush.restype = ctypes.c_int

        dpy = x11.XOpenDisplay(display.encode("ascii"))
        if not dpy:
            return False

        try:
            root = x11.XDefaultRootWindow(dpy)
            active_atom = x11.XInternAtom(dpy, b"_NET_ACTIVE_WINDOW", 0)
            for wid in wids:
                x11.XMapRaised(dpy, wid)
                if active_atom:
                    ev = _XEvent()
                    ev.xclient.type = _CLIENT_MESSAGE
                    ev.xclient.display = dpy
                    ev.xclient.window = wid
                    ev.xclient.message_type = active_atom
                    ev.xclient.format = 32
                    ev.xclient.data.l[0] = 2  # source indication: pager/external tool
                    ev.xclient.data.l[1] = 0
                    ev.xclient.data.l[2] = 0
                    x11.XSendEvent(
                        dpy,
                        root,
                        0,
                        _SUBSTRUCTURE_REDIRECT_MASK | _SUBSTRUCTURE_NOTIFY_MASK,
                        ctypes.byref(ev),
                    )
            x11.XFlush(dpy)
            return True
        finally:
            x11.XCloseDisplay(dpy)
    except Exception:
        return False

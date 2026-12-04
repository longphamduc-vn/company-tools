"""System tray icon with balloon notifications (pure pywin32, no extra deps)."""

from __future__ import annotations

import logging
import os
import sys
from typing import Callable, Dict

log = logging.getLogger(__name__)

_WM_TRAY = 0x0400 + 20          # WM_USER + 20
_ID_SCAN, _ID_LOGS, _ID_QUIT = 1001, 1002, 1003
_IDI_SHIELD = 32518
TITLE = "Excel KING Cleaner"


class TrayIcon:
    def __init__(self, on_scan: Callable[[], None], on_open_logs: Callable[[], None],
                 on_quit: Callable[[], None]):
        import win32api
        import win32con
        import win32gui

        self._gui, self._con = win32gui, win32con
        self._handlers: Dict[int, Callable[[], None]] = {
            _ID_SCAN: on_scan, _ID_LOGS: on_open_logs, _ID_QUIT: on_quit}
        self._taskbar_created = win32gui.RegisterWindowMessage("TaskbarCreated")

        wc = win32gui.WNDCLASS()
        wc.hInstance = win32api.GetModuleHandle(None)
        wc.lpszClassName = "KingCleanerTrayWindow"
        wc.lpfnWndProc = {
            _WM_TRAY: self._on_tray,
            win32con.WM_COMMAND: self._on_command,
            self._taskbar_created: self._on_taskbar_created,
        }
        try:
            win32gui.RegisterClass(wc)
        except win32gui.error:
            pass  # already registered in this process
        self.hwnd = win32gui.CreateWindow(wc.lpszClassName, TITLE, 0, 0, 0, 0, 0, 0, 0, wc.hInstance, None)
        self._icon = self._load_icon()
        self._add()

    def _load_icon(self):
        gui, con = self._gui, self._con
        ico = os.path.join(getattr(sys, "_MEIPASS", os.path.dirname(__file__)), "kingcleaner.ico")
        if os.path.exists(ico):
            try:
                return gui.LoadImage(0, ico, con.IMAGE_ICON, 0, 0, con.LR_LOADFROMFILE | con.LR_DEFAULTSIZE)
            except Exception:
                pass
        try:
            return gui.LoadIcon(0, _IDI_SHIELD)
        except Exception:
            return gui.LoadIcon(0, con.IDI_APPLICATION)

    def _add(self) -> None:
        nid = (self.hwnd, 0, self._gui.NIF_ICON | self._gui.NIF_MESSAGE | self._gui.NIF_TIP,
               _WM_TRAY, self._icon, f"{TITLE} — đang bảo vệ Excel")
        self._gui.Shell_NotifyIcon(self._gui.NIM_ADD, nid)

    def notify(self, text: str, warn: bool = False) -> None:
        flags = 0x2 if warn else 0x1   # NIIF_WARNING / NIIF_INFO
        nid = (self.hwnd, 0, self._gui.NIF_INFO, _WM_TRAY, self._icon, TITLE,
               text[:255], 10000, TITLE, flags)
        try:
            self._gui.Shell_NotifyIcon(self._gui.NIM_MODIFY, nid)
        except Exception:
            log.exception("balloon failed")

    def remove(self) -> None:
        try:
            self._gui.Shell_NotifyIcon(self._gui.NIM_DELETE, (self.hwnd, 0))
        except Exception:
            pass
        try:
            self._gui.DestroyWindow(self.hwnd)
        except Exception:
            pass

    # ------------------------------------------------------------ window procs
    def _on_taskbar_created(self, hwnd, msg, wparam, lparam):
        self._add()   # Explorer restarted
        return 0

    def _on_tray(self, hwnd, msg, wparam, lparam):
        if lparam in (self._con.WM_RBUTTONUP, self._con.WM_CONTEXTMENU, self._con.WM_LBUTTONUP):
            self._show_menu()
        return 0

    def _show_menu(self) -> None:
        gui, con = self._gui, self._con
        menu = gui.CreatePopupMenu()
        gui.AppendMenu(menu, con.MF_STRING, _ID_SCAN, "Quét ngay")
        gui.AppendMenu(menu, con.MF_STRING, _ID_LOGS, "Mở nhật ký")
        gui.AppendMenu(menu, con.MF_SEPARATOR, 0, "")
        gui.AppendMenu(menu, con.MF_STRING, _ID_QUIT, "Thoát Excel KING Cleaner")
        x, y = gui.GetCursorPos()
        gui.SetForegroundWindow(self.hwnd)
        gui.TrackPopupMenu(menu, con.TPM_LEFTALIGN | con.TPM_BOTTOMALIGN, x, y, 0, self.hwnd, None)
        gui.PostMessage(self.hwnd, con.WM_NULL, 0, 0)
        gui.DestroyMenu(menu)

    def _on_command(self, hwnd, msg, wparam, lparam):
        handler = self._handlers.get(wparam & 0xFFFF)
        if handler:
            try:
                handler()
            except Exception:
                log.exception("menu handler failed")
        return 0

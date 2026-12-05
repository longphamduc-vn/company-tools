import os
import subprocess
import sys
import time

import pytest

from kingcleaner import vbadialog

MSG = "An error occurred while loading 'KING'.  Do you want to continue loading the project?"
TITLE = "Microsoft Visual Basic for Applications"


@pytest.mark.parametrize("title,text,expected", [
    (TITLE, MSG, True),
    (TITLE, "Đã xảy ra lỗi khi tải “KING”. Bạn có muốn tiếp tục tải dự án không?", True),
    (TITLE, "An error occurred while loading 'MARKING'.", False),
    (TITLE, "An error occurred while loading 'KING2'.", False),
    ("Microsoft Excel", MSG, False),
    (TITLE, "Compile error", False),
])
def test_is_king_load_error(title, text, expected):
    assert vbadialog.is_king_load_error(title, [text]) is expected


@pytest.mark.skipif(os.name != "nt", reason="Win32 dialog")
@pytest.mark.parametrize("text,answered", [(MSG, True), ("Something else 'Module1'", False)])
def test_try_answer_presses_yes_on_real_dialog(text, answered):
    # A MessageBox(MB_YESNO) is a genuine #32770 dialog with Static text and IDYES/IDNO.
    code = ("import ctypes,sys;"
            f"r=ctypes.windll.user32.MessageBoxW(0,{text!r},{TITLE!r},0x24);"
            "print(r);sys.stdout.flush()")
    proc = subprocess.Popen([sys.executable, "-c", code], stdout=subprocess.PIPE, text=True)
    try:
        hwnd = 0
        user32 = vbadialog._user32
        user32.FindWindowW.argtypes = [vbadialog.wintypes.LPCWSTR, vbadialog.wintypes.LPCWSTR]
        user32.FindWindowW.restype = vbadialog.wintypes.HWND
        for _ in range(100):
            hwnd = user32.FindWindowW("#32770", TITLE)
            if hwnd:
                break
            time.sleep(0.05)
        assert hwnd, "dialog did not appear"
        result = vbadialog.try_answer(hwnd, require_excel=False)
        if answered:
            assert result and "KING" in result
            out, _ = proc.communicate(timeout=5)
            assert out.strip() == str(vbadialog.IDYES)
        else:
            assert result is None
            # not ours: still open; close it with "No"
            user32.PostMessageW(hwnd, 0x0111, 7, 0)
            out, _ = proc.communicate(timeout=5)
            assert out.strip() == "7"
        # and never for a dialog owned by a non-Excel process
    finally:
        if proc.poll() is None:
            proc.kill()


def test_requires_excel_process():
    # our own (python) process windows are never answered when require_excel=True
    assert vbadialog.try_answer(0) is None


COPY_TEXTS = ["Run-time error '1004':", "Copy method of Module class failed"]


@pytest.mark.parametrize("title,texts,expected", [
    ("Microsoft Visual Basic", COPY_TEXTS, True),
    ("Microsoft Visual Basic", ["Run-time error '1004':", "Copy method of Worksheet class failed"], False),
    ("Microsoft Visual Basic", ["Run-time error '9':", "Copy method of Module class failed"], False),
    ("Microsoft Excel", COPY_TEXTS, False),
])
def test_is_king_copy_error(title, texts, expected):
    assert vbadialog.is_king_copy_error(title, texts) is expected


def test_pick_end_button():
    assert vbadialog.pick_end_button([(1, "&Continue"), (2, "&End"), (3, "&Debug"), (4, "&Help")]) == 2
    assert vbadialog.pick_end_button([(1, "Tiếp tục"), (2, "X"), (3, "Gỡ lỗi"), (4, "Trợ giúp")]) == 2
    assert vbadialog.pick_end_button([(1, "OK"), (2, "Cancel")]) is None


@pytest.mark.skipif(os.name != "nt", reason="Win32 dialog")
def test_handle_presses_second_button_on_real_copy_error_box():
    # MB_CANCELTRYCONTINUE|MB_HELP = 4 buttons like the VBA box; the 2nd is "Try Again" (ID 10)
    text = "Run-time error '1004':\n\nCopy method of Module class failed"
    title = "Microsoft Visual Basic"
    code = ("import ctypes,sys;"
            f"r=ctypes.windll.user32.MessageBoxW(0,{text!r},{title!r},0x4006);"
            "print(r);sys.stdout.flush()")
    proc = subprocess.Popen([sys.executable, "-c", code], stdout=subprocess.PIPE, text=True)
    try:
        user32 = vbadialog._user32
        user32.FindWindowW.argtypes = [vbadialog.wintypes.LPCWSTR, vbadialog.wintypes.LPCWSTR]
        user32.FindWindowW.restype = vbadialog.wintypes.HWND
        hwnd = 0
        for _ in range(100):
            hwnd = user32.FindWindowW("#32770", title)
            if hwnd:
                break
            time.sleep(0.05)
        assert hwnd, "dialog did not appear"
        found = vbadialog.handle(hwnd, require_excel=False)
        assert found and found[0] == vbadialog.KING_COPY_ERROR
        out, _ = proc.communicate(timeout=5)
        assert out.strip() == "10"
    finally:
        if proc.poll() is None:
            proc.kill()

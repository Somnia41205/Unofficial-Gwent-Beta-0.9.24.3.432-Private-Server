"""
The launcher's icon next to the clock and the messages that come from it. Behind both is a window
that nobody sees. It also makes sure that the launcher runs only once: a second one finds that
window, tells it to bring the first one forward and quits.
"""

import ctypes
from ctypes import wintypes as w

WINDOW = "GwentBetaLauncher"
FROM_ICON, COME_FORWARD = 0x8001, 0x8002        # our own messages, WM_APP + 1 and + 2
CLICKS = (0x0202, 0x0405)                       # WM_LBUTTONUP, NIN_BALLOONUSERCLICK
RIGHT_CLICK = 0x0205
ADD, MODIFY, DELETE = 0, 1, 2

_result = ctypes.c_ssize_t
_Procedure = ctypes.WINFUNCTYPE(_result, w.HWND, w.UINT, w.WPARAM, w.LPARAM)


class _Class(ctypes.Structure):     # WNDCLASSW
    _fields_ = [("style", w.UINT), ("procedure", _Procedure), ("extra", ctypes.c_int * 2), ("instance", w.HINSTANCE),
                ("icon", w.HICON), ("cursor", w.HANDLE), ("background", w.HBRUSH), ("menu", w.LPCWSTR), ("name", w.LPCWSTR)]


class _Icon(ctypes.Structure):      # NOTIFYICONDATAW
    _fields_ = [("size", w.DWORD), ("window", w.HWND), ("id", w.UINT), ("flags", w.UINT), ("message", w.UINT),
                ("icon", w.HICON), ("tip", w.WCHAR * 128), ("state", w.DWORD), ("state_mask", w.DWORD),
                ("text", w.WCHAR * 256), ("version", w.UINT), ("title", w.WCHAR * 64), ("text_flags", w.DWORD),
                ("guid", ctypes.c_byte * 16), ("text_icon", w.HICON)]


user32, shell32, kernel32 = (ctypes.WinDLL(name) for name in ("user32", "shell32", "kernel32"))
for function, result, *arguments in (
        (kernel32.GetModuleHandleW, w.HMODULE, w.LPCWSTR),
        (user32.DefWindowProcW, _result, w.HWND, w.UINT, w.WPARAM, w.LPARAM),
        (user32.CreateWindowExW, w.HWND, w.DWORD, w.LPCWSTR, w.LPCWSTR, w.DWORD, *[ctypes.c_int] * 4, w.HWND, w.HMENU,
         w.HINSTANCE, w.LPVOID),
        (user32.DestroyWindow, w.BOOL, w.HWND),
        (user32.UnregisterClassW, w.BOOL, w.LPCWSTR, w.HINSTANCE),
        (user32.FindWindowW, w.HWND, w.LPCWSTR, w.LPCWSTR),
        (user32.PostMessageW, w.BOOL, w.HWND, w.UINT, w.WPARAM, w.LPARAM),
        (user32.LoadImageW, w.HANDLE, w.HINSTANCE, w.LPCWSTR, w.UINT, ctypes.c_int, ctypes.c_int, w.UINT),
        (user32.CreatePopupMenu, w.HMENU),
        (user32.AppendMenuW, w.BOOL, w.HMENU, w.UINT, ctypes.c_size_t, w.LPCWSTR),
        (user32.TrackPopupMenu, w.BOOL, w.HMENU, w.UINT, ctypes.c_int, ctypes.c_int, ctypes.c_int, w.HWND, w.LPVOID),
        (user32.DestroyMenu, w.BOOL, w.HMENU),
        (user32.SetForegroundWindow, w.BOOL, w.HWND),
        (shell32.Shell_NotifyIconW, w.BOOL, w.DWORD, ctypes.POINTER(_Icon))):
    function.restype, function.argtypes = result, arguments


def bring_forward(name):
    """Show the launcher that runs already. False if there is none. name tells launchers of
    different users or test runs apart."""
    window = user32.FindWindowW(WINDOW, name)
    if window:
        user32.AllowSetForegroundWindow(-1)
        user32.PostMessageW(window, COME_FORWARD, 0, 0)
    return bool(window)


class Tray:
    def __init__(self, name, icon_file, title, on_open, on_quit):
        """on_open and on_quit are called from within a Windows message, so they must not touch
        tkinter themselves."""
        self.on_open, self.on_quit = on_open, on_quit
        self.shown = False
        instance = kernel32.GetModuleHandleW(None)
        self._procedure = _Procedure(self._message)     # must live as long as the window
        user32.RegisterClassW(ctypes.byref(_Class(procedure=self._procedure, instance=instance, name=WINDOW)))
        self.window = user32.CreateWindowExW(0, WINDOW, name, 0, 0, 0, 0, 0, None, None, instance, None)
        small = user32.GetSystemMetrics(49)     # SM_CXSMICON
        self.icon = _Icon(size=ctypes.sizeof(_Icon), window=self.window, id=1, message=FROM_ICON, tip=title, title=title,
                          icon=user32.LoadImageW(None, icon_file, 1, small, small, 0x10))      # LR_LOADFROMFILE

    def _notify(self, what, flags=0):
        self.icon.flags = flags
        return bool(shell32.Shell_NotifyIconW(what, ctypes.byref(self.icon)))

    def show(self):
        """False if there is no place for icons, as in Steam's game mode."""
        self.shown = self.shown or self._notify(ADD, 1 | 2 | 4)     # message, icon and tip are set
        return self.shown

    def hide(self):
        if self.shown:
            self._notify(DELETE)
        self.shown = False

    def tell(self, text):
        """A message from Windows. The icon has to stay for as long as it should be seen."""
        if self.show():
            self.icon.text = text[:255]
            self._notify(MODIFY, 16)

    def close(self):
        self.hide()
        user32.DestroyWindow(self.window)
        user32.UnregisterClassW(WINDOW, kernel32.GetModuleHandleW(None))

    def _message(self, window, message, wparam, lparam):
        if message == COME_FORWARD or message == FROM_ICON and lparam in CLICKS:
            self.on_open()
        elif message == FROM_ICON and lparam == RIGHT_CLICK:
            self._menu()
        else:
            return user32.DefWindowProcW(window, message, wparam, lparam)
        return 0

    def _menu(self):
        menu, place = user32.CreatePopupMenu(), w.POINT()
        user32.AppendMenuW(menu, 0, 1, "Open")
        user32.AppendMenuW(menu, 0, 2, "Quit")
        user32.GetCursorPos(ctypes.byref(place))
        user32.SetForegroundWindow(self.window)     # otherwise a click elsewhere would not close it
        chosen = user32.TrackPopupMenu(menu, 0x100, place.x, place.y, 0, self.window, None)     # TPM_RETURNCMD
        user32.DestroyMenu(menu)
        if chosen:
            (self.on_open if chosen == 1 else self.on_quit)()

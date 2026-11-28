"""Управление мышью и клавиатурой через WinAPI (ctypes, без сторонних библиотек)."""
import ctypes
import time
from ctypes import wintypes

user32 = ctypes.WinDLL("user32", use_last_error=True)

INPUT_MOUSE, INPUT_KEYBOARD = 0, 1
KEYEVENTF_KEYUP, KEYEVENTF_UNICODE = 0x0002, 0x0004
MOUSE = {"left": (0x0002, 0x0004), "right": (0x0008, 0x0010), "middle": (0x0020, 0x0040)}

VK = {
    "ctrl": 0x11, "control": 0x11, "shift": 0x10, "alt": 0x12, "win": 0x5B,
    "enter": 0x0D, "ввод": 0x0D, "esc": 0x1B, "escape": 0x1B, "tab": 0x09, "space": 0x20, "пробел": 0x20,
    "backspace": 0x08, "delete": 0x2E, "del": 0x2E, "home": 0x24, "end": 0x23,
    "pageup": 0x21, "pagedown": 0x22, "up": 0x26, "down": 0x28, "left": 0x25, "right": 0x27,
    "вверх": 0x26, "вниз": 0x28, "влево": 0x25, "вправо": 0x27, "printscreen": 0x2C,
}
VK.update({f"f{i}": 0x6F + i for i in range(1, 13)})
VK.update({chr(c): c for c in range(ord("0"), ord("9") + 1)})
VK.update({chr(c).lower(): c for c in range(ord("A"), ord("Z") + 1)})


class KEYBDINPUT(ctypes.Structure):
    _fields_ = [("wVk", wintypes.WORD), ("wScan", wintypes.WORD), ("dwFlags", wintypes.DWORD),
                ("time", wintypes.DWORD), ("dwExtraInfo", ctypes.c_size_t)]


class MOUSEINPUT(ctypes.Structure):
    _fields_ = [("dx", wintypes.LONG), ("dy", wintypes.LONG), ("mouseData", wintypes.DWORD),
                ("dwFlags", wintypes.DWORD), ("time", wintypes.DWORD), ("dwExtraInfo", ctypes.c_size_t)]


class _U(ctypes.Union):
    _fields_ = [("ki", KEYBDINPUT), ("mi", MOUSEINPUT), ("pad", ctypes.c_byte * 32)]


class INPUT(ctypes.Structure):
    _fields_ = [("type", wintypes.DWORD), ("u", _U)]


def _send(*inputs):
    arr = (INPUT * len(inputs))(*inputs)
    user32.SendInput(len(inputs), arr, ctypes.sizeof(INPUT))


def _key(vk=0, scan=0, flags=0):
    i = INPUT(type=INPUT_KEYBOARD)
    i.u.ki = KEYBDINPUT(vk, scan, flags, 0, 0)
    return i


def screen_size():
    return user32.GetSystemMetrics(0), user32.GetSystemMetrics(1)


def cursor_pos():
    p = wintypes.POINT()
    user32.GetCursorPos(ctypes.byref(p))
    return p.x, p.y


def move(x, y, smooth=True):
    if smooth:  # плавное движение — видно, что курсором управляет ИИ
        x0, y0 = cursor_pos()
        steps = 25
        for s in range(1, steps + 1):
            t = s / steps
            t = t * t * (3 - 2 * t)
            user32.SetCursorPos(int(x0 + (x - x0) * t), int(y0 + (y - y0) * t))
            time.sleep(0.012)
    user32.SetCursorPos(int(x), int(y))


def click(x=None, y=None, button="left", double=False):
    if x is not None and y is not None:
        move(x, y)
    down, up = MOUSE.get(button, MOUSE["left"])
    for _ in range(2 if double else 1):
        a, b = INPUT(type=INPUT_MOUSE), INPUT(type=INPUT_MOUSE)
        a.u.mi = MOUSEINPUT(0, 0, 0, down, 0, 0)
        b.u.mi = MOUSEINPUT(0, 0, 0, up, 0, 0)
        _send(a, b)
        time.sleep(0.06)


def type_text(text, delay=0.01):
    for ch in text:
        if ch == "\n":
            press("enter")
            continue
        code = ord(ch)
        _send(_key(scan=code, flags=KEYEVENTF_UNICODE), _key(scan=code, flags=KEYEVENTF_UNICODE | KEYEVENTF_KEYUP))
        time.sleep(delay)


def press(combo):
    """'ctrl+s', 'enter', 'win+r', 'alt+f4'..."""
    keys = [k.strip().lower() for k in combo.replace(" ", "+").split("+") if k.strip()]
    vks = []
    for k in keys:
        if k not in VK:
            raise ValueError(f"неизвестная клавиша: {k}")
        vks.append(VK[k])
    _send(*[_key(vk=v) for v in vks])
    time.sleep(0.03)
    _send(*[_key(vk=v, flags=KEYEVENTF_KEYUP) for v in reversed(vks)])

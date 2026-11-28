"""Согласие прямо на компьютере: нативное окно Windows «Разрешить?».

Evolve Code НИЧЕГО не делает на компьютере, пока человек за этой машиной не нажмёт
«Да» в системном окне. Это окно появляется на самом компьютере, даже если команда
пришла из чата по сети. Так управление остаётся под контролем того, кто сидит за ПК.
"""
import platform

IS_WINDOWS = platform.system() == "Windows"

MB_YESNO = 0x4
MB_ICONWARNING = 0x30
MB_DEFBUTTON2 = 0x100          # по умолчанию выделена кнопка «Нет»
MB_SETFOREGROUND = 0x10000
MB_TOPMOST = 0x40000
IDYES = 6


def available():
    return IS_WINDOWS


def ask(desc, detail=""):
    """Показать окно на компьютере. True — человек разрешил, False — отказал/недоступно."""
    if not IS_WINDOWS:
        return False
    import ctypes
    text = f"Evolve хочет выполнить на этом компьютере:\n\n{desc}"
    if detail:
        text += f"\n\n{detail}"
    text += "\n\nРазрешить? (Да — выполнить, Нет — отклонить)"
    flags = MB_YESNO | MB_ICONWARNING | MB_DEFBUTTON2 | MB_SETFOREGROUND | MB_TOPMOST
    try:
        res = ctypes.windll.user32.MessageBoxW(0, text, "Evolve Code — разрешение", flags)
    except Exception:
        return False
    return res == IDYES

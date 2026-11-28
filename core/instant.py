"""Мгновенные точные ответы — то, чего не даёт обучение по текстам.

Две функции (из 5 новых возможностей Evolve):
  • КАЛЬКУЛЯТОР — считает выражения и проценты («сколько будет 15*23», «25% от 80»).
  • СИСТЕМА/ВРЕМЯ — время, дата, день недели, заряд батареи, память, диск, имя ПК.
Вызывается ПЕРЕД поиском по знаниям: если подходит — отвечает сразу с уверенностью 0.99.
"""
import ast
import datetime
import math
import operator
import os
import platform
import re
import shutil

from .text import normalize

MONTHS = ["", "января", "февраля", "марта", "апреля", "мая", "июня",
          "июля", "августа", "сентября", "октября", "ноября", "декабря"]
WEEKDAYS = ["понедельник", "вторник", "среда", "четверг", "пятница", "суббота", "воскресенье"]

_OPS = {ast.Add: operator.add, ast.Sub: operator.sub, ast.Mult: operator.mul,
        ast.Div: operator.truediv, ast.Pow: operator.pow, ast.Mod: operator.mod,
        ast.USub: operator.neg, ast.UAdd: operator.pos, ast.FloorDiv: operator.floordiv}
_FUNCS = {"sqrt": math.sqrt, "корень": math.sqrt, "sin": math.sin, "cos": math.cos, "tan": math.tan,
          "log": math.log, "ln": math.log, "abs": abs, "round": round, "факториал": math.factorial}
_WORDS = {"плюс": "+", "минус": "-", "умножить на": "*", "умножить": "*", "раз": "*", "делить на": "/",
          "делить": "/", "разделить на": "/", "в степени": "**", "степень": "**", "корень из": "sqrt",
          "x": "*", "х": "*", "×": "*", "÷": "/", "·": "*", ",": "."}


def _eval(node):
    if isinstance(node, ast.Constant):
        if not isinstance(node.value, (int, float)):
            raise ValueError
        return node.value
    if isinstance(node, ast.BinOp):
        return _OPS[type(node.op)](_eval(node.left), _eval(node.right))
    if isinstance(node, ast.UnaryOp):
        return _OPS[type(node.op)](_eval(node.operand))
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in _FUNCS:
        return _FUNCS[node.func.id](*[_eval(a) for a in node.args])
    raise ValueError


def _fmt(n):
    if isinstance(n, float):
        if math.isinf(n) or math.isnan(n):
            return str(n)
        if abs(n - round(n)) < 1e-9:
            return str(int(round(n)))
        return f"{n:.6f}".rstrip("0").rstrip(".")
    return str(n)


def calc(text):
    low = normalize(text)
    m = re.search(r"(\d+(?:[.,]\d+)?)\s*%\s*(?:от|из)\s*(\d+(?:[.,]\d+)?)", low)
    if m:  # «25% от 80»
        a, b = float(m.group(1).replace(",", ".")), float(m.group(2).replace(",", "."))
        return f"{_fmt(a)}% от {_fmt(b)} = {_fmt(a / 100 * b)}"
    expr = low
    for w, s in sorted(_WORDS.items(), key=lambda kv: -len(kv[0])):
        expr = expr.replace(w, s)
    expr = re.sub(r"(?:сколько|будет|скольк|чему равно|посчитай|вычисли|реши|equals?|=|\?)", " ", expr)
    for name in _FUNCS:
        expr = re.sub(rf"\b{name}\s+(\d+(?:\.\d+)?)", rf"{name}(\1)", expr)  # «корень 144» → sqrt(144)
    expr = expr.strip()
    if not re.search(r"\d", expr) or not re.search(r"[-+*/%()]|sqrt|sin|cos|tan|log|abs", expr):
        return None
    if not re.fullmatch(r"[\d\s.,+\-*/%()a-zв-я]+", expr):  # только математика, ничего лишнего
        return None
    try:
        val = _eval(ast.parse(expr.replace(",", "."), mode="eval").body)
    except Exception:
        return None
    return f"{expr.replace('**', '^')} = {_fmt(val)}"


def _battery():
    import ctypes

    class S(ctypes.Structure):
        _fields_ = [("ACLineStatus", ctypes.c_byte), ("BatteryFlag", ctypes.c_byte),
                    ("BatteryLifePercent", ctypes.c_byte), ("Reserved", ctypes.c_byte),
                    ("BatteryLifeTime", ctypes.c_ulong), ("BatteryFullLifeTime", ctypes.c_ulong)]
    s = S()
    if not ctypes.windll.kernel32.GetSystemPowerStatus(ctypes.byref(s)):
        return None
    pct = s.BatteryLifePercent
    if pct == 255:
        return "Батарея не обнаружена (это стационарный ПК или данные недоступны)."
    plug = "заряжается от сети 🔌" if s.ACLineStatus == 1 else "работает от батареи 🔋"
    return f"Заряд батареи: {pct}% — {plug}"


def _memory():
    import ctypes

    class MS(ctypes.Structure):
        _fields_ = [("dwLength", ctypes.c_ulong), ("dwMemoryLoad", ctypes.c_ulong),
                    ("ullTotalPhys", ctypes.c_ulonglong), ("ullAvailPhys", ctypes.c_ulonglong),
                    ("ullTotalPageFile", ctypes.c_ulonglong), ("ullAvailPageFile", ctypes.c_ulonglong),
                    ("ullTotalVirtual", ctypes.c_ulonglong), ("ullAvailVirtual", ctypes.c_ulonglong),
                    ("ullAvailExtendedVirtual", ctypes.c_ulonglong)]
    m = MS()
    m.dwLength = ctypes.sizeof(MS)
    if not ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(m)):
        return None
    gb = 1024 ** 3
    used = (m.ullTotalPhys - m.ullAvailPhys) / gb
    return f"Оперативная память: {used:.1f} из {m.ullTotalPhys / gb:.1f} ГБ занято ({m.dwMemoryLoad}%)."


def system_answer(text):
    low = normalize(text)
    now = datetime.datetime.now()
    if re.search(r"\b(который час|сколько времени|текущее время|what time)\b", low):
        return f"Сейчас {now:%H:%M} ({now:%H:%M:%S})."
    if re.search(r"\b(какое (сегодня )?число|какая (сегодня )?дата|сегодняшн|what date|какой день недели)\b", low):
        wd = WEEKDAYS[now.weekday()]
        return f"Сегодня {now.day} {MONTHS[now.month]} {now.year} года, {wd}."
    if re.search(r"\b(какой (сейчас )?год)\b", low):
        return f"Сейчас {now.year} год."
    if re.search(r"\b(батаре|заряд|battery|аккумулятор)\b", low):
        return _battery()
    if re.search(r"\b(сколько (оперативной )?памяти|озу|оперативк|память|ram|memory)\b", low):
        return _memory()
    if re.search(r"\b(место на диске|сколько места|диск|свободно на|disk space)\b", low):
        total, used, free = shutil.disk_usage(os.path.expanduser("~"))
        gb = 1024 ** 3
        return f"Системный диск: свободно {free / gb:.0f} ГБ из {total / gb:.0f} ГБ."
    if re.search(r"\b(имя компьютера|как называется (мой )?компьютер|версия windows|какая у меня система|computer name)\b", low):
        return f"Компьютер: {platform.node()} · {platform.system()} {platform.release()}."
    return None


def answer(text):
    """→ (ответ, тип) или None. Тип нужен только для метки в журнале."""
    s = system_answer(text)
    if s:
        return s, "система"
    c = calc(text)
    if c:
        return c, "калькулятор"
    return None

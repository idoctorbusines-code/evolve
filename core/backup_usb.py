"""Хранение: основное — на компьютере, резервное — на USB-флешку.

- флешка определяется надёжно (тип диска REMOVABLE), без жёстко прописанных букв;
- резервная копия — целостный снимок brain.db (VACUUM INTO) + проверка по SHA-256;
- копирование атомарное (os.replace) — защита от обрыва USB во время записи;
- данные на компьютере НЕ удаляются после копирования;
- есть восстановление из копии (с резервом текущей базы).

На не-Windows (облачный Linux) флешек нет — модуль просто ничего не находит.
"""
import ctypes
import hashlib
import json
import os
import platform
import shutil
import sqlite3
import threading
import time

from .config import DATA_DIR

IS_WIN = platform.system() == "Windows"
FOLDER = "EvolveAI_Backup"
_last = {"drive": None, "at": 0}


def removable_drives():
    if not IS_WIN:
        return []
    out = []
    try:
        mask = ctypes.windll.kernel32.GetLogicalDrives()
        for i in range(26):
            if mask & (1 << i):
                letter = f"{chr(65 + i)}:\\"
                if ctypes.windll.kernel32.GetDriveTypeW(letter) == 2:  # DRIVE_REMOVABLE
                    out.append(letter)
    except Exception:
        pass
    return out


def _dst(drive):
    return os.path.join(drive, FOLDER)


def _hash(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 16), b""):
            h.update(chunk)
    return h.hexdigest()


def backup(drive=None):
    drives = removable_drives()
    drive = drive or (drives[0] if drives else None)
    if not drive:
        return {"ok": False, "error": "Флешка не найдена"}
    try:
        dst = _dst(drive)
        os.makedirs(os.path.join(dst, "data"), exist_ok=True)
        db_path = os.path.join(DATA_DIR, "brain.db")
        tmp = os.path.join(dst, "data", "brain.db.tmp")
        if os.path.exists(tmp):
            os.remove(tmp)
        con = sqlite3.connect(db_path, timeout=60)
        con.execute("VACUUM INTO ?", (tmp,))   # целостный снимок
        con.close()
        final = os.path.join(dst, "data", "brain.db")
        os.replace(tmp, final)                 # атомарно — не бьётся при обрыве USB
        info = {"time": time.time(), "sha256": _hash(final), "size": os.path.getsize(final)}
        with open(os.path.join(dst, "backup.json"), "w", encoding="utf-8") as f:
            json.dump(info, f)
        _last.update(drive=drive, at=info["time"])
        return {"ok": True, "drive": drive, "path": dst, "sha256": info["sha256"][:12], "size": info["size"]}
    except Exception as e:
        return {"ok": False, "error": str(e)}


def verify(drive):
    meta = os.path.join(_dst(drive), "backup.json")
    db_path = os.path.join(_dst(drive), "data", "brain.db")
    if not os.path.exists(meta) or not os.path.exists(db_path):
        return {"ok": False, "error": "Резервной копии нет"}
    info = json.load(open(meta, encoding="utf-8"))
    ok = _hash(db_path) == info["sha256"]
    return {"ok": ok, "time": info["time"], "error": None if ok else "Копия повреждена"}


def restore(drive):
    src = os.path.join(_dst(drive), "data", "brain.db")
    if not os.path.exists(src):
        return {"ok": False, "error": "Нет копии на флешке"}
    v = verify(drive)
    if not v["ok"]:
        return {"ok": False, "error": v.get("error", "Копия повреждена")}
    cur = os.path.join(DATA_DIR, "brain.db")
    try:
        if os.path.exists(cur):
            shutil.copy2(cur, cur + ".before_restore")   # не теряем текущую
        for ext in ("-wal", "-shm"):
            try:
                os.remove(cur + ext)
            except OSError:
                pass
        shutil.copy2(src, cur)
        return {"ok": True, "restored_from": drive}
    except Exception as e:
        return {"ok": False, "error": str(e)}


def status():
    drives = removable_drives()
    out = {"usb": drives, "last_drive": _last["drive"], "last_at": _last["at"], "backups": []}
    for d in drives:
        meta = os.path.join(_dst(d), "backup.json")
        if os.path.exists(meta):
            try:
                info = json.load(open(meta, encoding="utf-8"))
                out["backups"].append({"drive": d, "time": info["time"], "size": info["size"],
                                       "valid": verify(d)["ok"]})
            except Exception:
                pass
    return out


def start_auto_backup(minutes=20):
    """Фоновая авто-копия: при появлении новой флешки и далее раз в N минут."""
    if not IS_WIN:
        return
    seen = set()

    def loop():
        while True:
            try:
                for d in removable_drives():
                    fresh = d not in seen
                    if fresh or time.time() - _last["at"] > minutes * 60:
                        r = backup(d)
                        if r.get("ok"):
                            seen.add(d)
            except Exception:
                pass
            time.sleep(15)

    threading.Thread(target=loop, daemon=True).start()

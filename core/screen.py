"""Живой экран (Windows): захват экрана компьютера в PNG через .NET.

Используется панелью наблюдения владельца. На не-Windows (например, облако Render)
функция недоступна — честно сообщаем об этом. Кадры кэшируются, чтобы не запускать
захват чаще раза в секунду.
"""
import os
import subprocess
import time

from .config import DATA_DIR

_CACHE = {"t": 0.0, "data": None}
_MIN_GAP = 1.0


def available():
    return os.name == "nt"


def capture_png(max_w=1200, min_gap=_MIN_GAP):
    """PNG-байты уменьшенного снимка экрана или None, если недоступно."""
    if os.name != "nt":
        return None
    now = time.time()
    if _CACHE["data"] and now - _CACHE["t"] < min_gap:
        return _CACHE["data"]
    folder = os.path.join(DATA_DIR, "live")
    try:
        os.makedirs(folder, exist_ok=True)
    except Exception:
        return _CACHE["data"]
    fn = os.path.join(folder, "frame.png")
    ps = (
        "Add-Type -AssemblyName System.Windows.Forms,System.Drawing;"
        "$b=[System.Windows.Forms.SystemInformation]::VirtualScreen;"
        "$full=New-Object System.Drawing.Bitmap $b.Width,$b.Height;"
        "$g=[System.Drawing.Graphics]::FromImage($full);"
        "$g.CopyFromScreen($b.X,$b.Y,0,0,$full.Size);"
        f"$mw={int(max_w)};$sc=[Math]::Min(1.0,$mw/$b.Width);"
        "$w=[int]($b.Width*$sc);$h=[int]($b.Height*$sc);"
        "$small=New-Object System.Drawing.Bitmap $w,$h;"
        "$g2=[System.Drawing.Graphics]::FromImage($small);"
        "$g2.InterpolationMode=[System.Drawing.Drawing2D.InterpolationMode]::HighQualityBicubic;"
        "$g2.DrawImage($full,0,0,$w,$h);"
        f"$small.Save('{fn}',[System.Drawing.Imaging.ImageFormat]::Png);"
        "$g.Dispose();$g2.Dispose();$full.Dispose();$small.Dispose()"
    )
    try:
        subprocess.run(["powershell", "-NoProfile", "-STA", "-Command", ps],
                       capture_output=True, text=True, timeout=25, creationflags=0x08000000)
    except Exception:
        return _CACHE["data"]
    if os.path.exists(fn):
        try:
            with open(fn, "rb") as f:
                data = f.read()
            _CACHE.update(t=now, data=data)
            return data
        except Exception:
            return _CACHE["data"]
    return _CACHE["data"]

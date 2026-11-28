"""Evolve Code — режим разработчика: ИИ управляет компьютером.

Как это устроено:
1. parse(): фраза пользователя → план из действий (команда терминала, открыть приложение,
   установить программу через winget, мышь/клавиатура, файлы, шаблоны проектов).
2. Каждое действие имеет право (shell / apps / install / input / files) и риск
   (safe / normal / danger). Сервер выполняет действие ТОЛЬКО если пользователь
   включил это право, а в режиме «ask» — только после нажатия «Выполнить».
   Опасные действия (установка, удаление, реестр, выключение…) подтверждаются всегда.
3. Всё, что сделано, пишется в таблицу code_log.
4. «научи: фраза => команда» — ИИ запоминает свои макросы и потом узнаёт их.
"""
import json
import os
import re
import subprocess
import time

from . import db
from .text import normalize

PERMS = {
    "shell": "Выполнять команды в терминале",
    "apps": "Открывать приложения, сайты и папки",
    "install": "Устанавливать программы (winget)",
    "input": "Управлять мышью и клавиатурой",
    "files": "Создавать и читать файлы и проекты",
}

APPS = {
    "блокнот": "notepad", "notepad": "notepad", "калькулятор": "calc", "calculator": "calc",
    "проводник": "explorer", "explorer": "explorer", "paint": "mspaint", "пэйнт": "mspaint",
    "терминал": "wt", "terminal": "wt", "cmd": "cmd", "командную строку": "cmd", "powershell": "powershell",
    "vs code": "code", "vscode": "code", "visual studio code": "code", "код": "code",
    "браузер": "msedge", "edge": "msedge", "chrome": "chrome", "хром": "chrome", "firefox": "firefox",
    "диспетчер задач": "taskmgr", "task manager": "taskmgr", "настройки": "ms-settings:", "settings": "ms-settings:",
    "cursor": "cursor", "телеграм": "telegram", "telegram": "telegram", "spotify": "spotify:",
    "панель управления": "control", "ножницы": "snippingtool",
}
SITES = {
    "ютуб": "https://youtube.com", "youtube": "https://youtube.com", "гитхаб": "https://github.com",
    "github": "https://github.com", "гугл": "https://google.com", "google": "https://google.com",
    "stackoverflow": "https://stackoverflow.com", "chatgpt": "https://chatgpt.com", "gmail": "https://mail.google.com",
}
WINGET = {
    "python": "Python.Python.3.12", "питон": "Python.Python.3.12", "node": "OpenJS.NodeJS.LTS",
    "nodejs": "OpenJS.NodeJS.LTS", "node.js": "OpenJS.NodeJS.LTS", "git": "Git.Git", "гит": "Git.Git",
    "vs code": "Microsoft.VisualStudioCode", "vscode": "Microsoft.VisualStudioCode",
    "visual studio code": "Microsoft.VisualStudioCode", "cursor": "Anysphere.Cursor",
    "chrome": "Google.Chrome", "хром": "Google.Chrome", "firefox": "Mozilla.Firefox",
    "docker": "Docker.DockerDesktop", "postman": "Postman.Postman", "7zip": "7zip.7zip", "7-zip": "7zip.7zip",
    "telegram": "Telegram.TelegramDesktop", "телеграм": "Telegram.TelegramDesktop", "discord": "Discord.Discord",
    "obs": "OBSProject.OBSStudio", "java": "EclipseAdoptium.Temurin.21.JDK", "go": "GoLang.Go",
    "golang": "GoLang.Go", "rust": "Rustlang.Rustup", "github desktop": "GitHub.GitHubDesktop",
    "notepad++": "Notepad++.Notepad++", "vlc": "VideoLAN.VLC", "figma": "Figma.Figma",
    "windows terminal": "Microsoft.WindowsTerminal", "терминал": "Microsoft.WindowsTerminal",
    "powershell 7": "Microsoft.PowerShell", "sqlite": "SQLite.SQLite", "dbeaver": "dbeaver.dbeaver",
    "android studio": "Google.AndroidStudio", "unity": "Unity.UnityHub", "blender": "BlenderFoundation.Blender",
}
def _find_exe(*cands):
    for c in cands:
        c = os.path.expandvars(c)
        if os.path.exists(c):
            return c
    return None


# Приложения, которые НЕЛЬЗЯ открывать через shim вроде `code` (это .cmd —
# откроется только окно терминала). Ищем настоящий .exe.
APP_EXE = {
    "code": [r"%LocalAppData%\Programs\Microsoft VS Code\Code.exe",
             r"%ProgramFiles%\Microsoft VS Code\Code.exe",
             r"%ProgramFiles(x86)%\Microsoft VS Code\Code.exe"],
    "cursor": [r"%LocalAppData%\Programs\cursor\Cursor.exe"],
}


def app_open_action(desc, cmd_key, args=None):
    """Действие «открыть приложение». Для VS Code/Cursor находит реальный .exe."""
    if cmd_key in APP_EXE:
        exe = _find_exe(*APP_EXE[cmd_key])
        if exe:
            return act("open", desc, "apps", argv=[exe] + (args or []), target=exe)
    tgt = cmd_key if not args else cmd_key + " " + " ".join(f'"{a}"' for a in args)
    return act("open", desc, "apps", target=tgt)


DANGER_RE = re.compile(
    r"\b(format|diskpart|rd\s+/s|rmdir\s+/s|del\s+/[sqf]|erase|rm\s+-r|remove-item|shutdown|restart-computer|"
    r"reg\s+(delete|add)|bcdedit|cipher\s+/w|takeown|icacls|net\s+user|vssadmin|schtasks|set-mppreference|"
    r"attrib|wmic|sc\s+(delete|stop)|stop-process|taskkill|winget\s+(install|uninstall)|choco|pip\s+uninstall|"
    r"npm\s+uninstall|-encodedcommand|invoke-expression|iex|curl.*\|\s*(sh|bash|iex)|bitsadmin|certutil)\b",
    re.IGNORECASE)

VERBS = r"(?:открой|запусти|выполни|установи|поставь|кликни|клик|нажми|напечатай|напиши текст|введи|наведи|подвинь|" \
        r"создай|покажи|прочитай|перейди|подожди|сверни|open|run|install|click|press|type|create|show|wait)"


def workspace(con):
    ws = db.get_setting(con, "code_workspace") or os.path.join(os.path.expanduser("~"), "EvolveProjects")
    os.makedirs(ws, exist_ok=True)
    return ws


def _resolve(con, path):
    path = os.path.expandvars(os.path.expanduser(path.strip().strip('"')))
    if not os.path.isabs(path):
        path = os.path.join(db.get_setting(con, "code_cwd") or workspace(con), path)
    return os.path.normpath(path)


def _inside(con, path):
    ws = os.path.normcase(os.path.abspath(workspace(con)))
    return os.path.normcase(os.path.abspath(path)).startswith(ws)


def act(type_, desc, perm, risk="normal", **kw):
    return dict(type=type_, desc=desc, perm=perm, risk=risk, **kw)


# ---------- шаблоны проектов ----------
def project_template(con, kind, name):
    root = _resolve(con, name)
    files, cmds = {}, []
    if kind in ("python", "питон", "py"):
        files = {"main.py": 'def main():\n    print("Привет от Evolve Code!")\n\n\nif __name__ == "__main__":\n    main()\n',
                 "requirements.txt": "", "README.md": f"# {name}\n\nСоздано Evolve Code.\n"}
        cmds = ["python -m venv .venv"]
    elif kind == "flask":
        files = {"app.py": 'from flask import Flask, render_template\n\napp = Flask(__name__)\n\n\n@app.route("/")\n'
                           'def index():\n    return render_template("index.html")\n\n\nif __name__ == "__main__":\n'
                           '    app.run(debug=True)\n',
                 "templates/index.html": f"<!doctype html>\n<html lang=\"ru\">\n<head><meta charset=\"utf-8\"><title>{name}</title></head>\n"
                                         f"<body><h1>{name}</h1><p>Flask-проект от Evolve Code.</p></body>\n</html>\n",
                 "requirements.txt": "flask\n"}
        cmds = ["python -m venv .venv", r".venv\Scripts\python -m pip install -r requirements.txt"]
    elif kind in ("html", "сайт", "web"):
        files = {"index.html": f"<!doctype html>\n<html lang=\"ru\">\n<head>\n  <meta charset=\"utf-8\">\n  <title>{name}</title>\n"
                               "  <link rel=\"stylesheet\" href=\"style.css\">\n</head>\n<body>\n"
                               f"  <h1>{name}</h1>\n  <script src=\"script.js\"></script>\n</body>\n</html>\n",
                 "style.css": "body { font-family: system-ui; background: #0f1115; color: #e6e8ee; padding: 40px; }\n",
                 "script.js": "console.log('Evolve Code');\n"}
    elif kind in ("node", "nodejs", "js"):
        files = {"package.json": json.dumps({"name": re.sub(r"[^a-z0-9-]", "-", name.lower()), "version": "1.0.0",
                                             "main": "index.js", "scripts": {"start": "node index.js"}}, indent=2),
                 "index.js": "console.log('Привет от Evolve Code!');\n"}
    elif kind in ("react", "vite"):
        return [act("mkdir", f"Папка проектов {workspace(con)}", "files", path=workspace(con)),
                act("shell", f"Создать React-проект «{name}» (Vite)", "shell",
                    cmd=f"npm create vite@latest {name} -- --template react", cwd=workspace(con)),
                act("shell", "Установить зависимости", "shell", cmd="npm install", cwd=root),
                app_open_action("Открыть проект в VS Code", "code", [root])]
    else:
        return []
    out = [act("mkdir", f"Создать папку {root}", "files", path=root)]
    for rel, content in files.items():
        out.append(act("write_file", f"Создать {rel}", "files", path=os.path.join(root, rel), content=content))
    for c in cmds:
        out.append(act("shell", c, "shell", cmd=c, cwd=root))
    out.append(app_open_action("Открыть проект в VS Code", "code", [root]))
    return out


# ---------- разбор фраз ----------
def split_steps(text):
    parts = re.split(r"\s*(?:;|\n|,?\s+затем\s+|,?\s+потом\s+|,?\s+а потом\s+|,?\s+then\s+)\s*", text.strip())
    steps = []
    for p in parts:
        sub = re.split(rf"\s+и\s+(?={VERBS})", p, flags=re.IGNORECASE)
        steps.extend(s for s in sub if s.strip())
    return steps


def parse_one(con, s):
    t = s.strip()
    low = normalize(t)

    m = re.match(r"^(?:научи(?:сь)?|запомни|teach)\s*:?\s*(.+?)\s*(?:=>|->|=)\s*(.+)$", t, re.I | re.S)
    if m:
        return [act("macro_save", f"Запомнить: «{m.group(1)}» → {m.group(2)}", None, "safe",
                    phrase=m.group(1), command=m.group(2))]

    row = con.execute("SELECT id, command FROM macros WHERE phrase=?", (low,)).fetchone()
    if row:
        con.execute("UPDATE macros SET uses=uses+1 WHERE id=?", (row["id"],))
        con.commit()
        return parse(con, row["command"], depth=1)["actions"]

    m = re.match(r"^(?:выполни|запусти команду|команда|run|cmd|\$|>)\s*:?\s*(.+)$", t, re.I | re.S)
    if m:
        cmd = m.group(1).strip().strip("`")
        return [act("shell", cmd, "shell", "danger" if DANGER_RE.search(cmd) else "normal", cmd=cmd)]

    m = re.match(r"^(?:установи|поставь|скачай|install)\s+(.+)$", low)
    if m:
        name = m.group(1).strip(" .!")
        pkg = WINGET.get(name)
        if pkg:
            return [act("install", f"Установить {name} ({pkg}) через winget", "install", "danger", pkg=pkg, name=name)]
        return [act("shell", f"Найти «{name}» в каталоге winget", "shell", "safe", cmd=f'winget search "{name}"',
                    hint=f"Чтобы установить, напиши: выполни winget install --id <ID> -e")]

    m = re.match(r"^(?:создай|create|new)\s+(?:новый\s+)?(?:проект|project)\s+(\w+)\s*(\S+)?", low)
    if m:
        name = (re.search(r"(?:проект|project)\s+\w+\s+(\S+)", t, re.I) or [None, None])[1] or f"{m.group(1)}-app"
        acts = project_template(con, m.group(1), name)
        return acts or [act("say", f"Не знаю шаблон «{m.group(1)}». Есть: python, flask, html, node, react.", None, "safe")]

    m = re.match(r"^(?:создай|create)\s+(?:файл|file)\s+(\S+)\s*(?::|с текстом|with)?\s*(.*)$", t, re.I | re.S)
    if m:
        path = _resolve(con, m.group(1))
        return [act("write_file", f"Создать файл {path}", "files", "normal" if _inside(con, path) else "danger",
                    path=path, content=m.group(2))]

    m = re.match(r"^(?:создай|create)\s+(?:папку|folder|directory)\s+(.+)$", t, re.I)
    if m:
        path = _resolve(con, m.group(1))
        return [act("mkdir", f"Создать папку {path}", "files", "normal" if _inside(con, path) else "danger", path=path)]

    m = re.match(r"^(?:прочитай|покажи)\s+(?:файл)\s+(.+)$|^(?:cat|type)\s+(.+)$", t, re.I)
    if m:
        path = _resolve(con, m.group(1) or m.group(2))
        return [act("read_file", f"Прочитать {path}", "files", "safe", path=path)]

    m = re.match(r"^(?:покажи файлы|покажи папку|список файлов|файлы|ls|dir)\s*(.*)$", t, re.I)
    if m:
        path = _resolve(con, m.group(1) or ".")
        return [act("list_dir", f"Файлы в {path}", "files", "safe", path=path)]

    m = re.match(r"^(?:перейди в|перейди|cd)\s+(.+)$", t, re.I)
    if m:
        return [act("cd", f"Рабочая папка → {_resolve(con, m.group(1))}", "files", "safe", path=_resolve(con, m.group(1)))]

    m = re.match(r"^(двойной клик|правый клик|кликни|клик|click|double click|right click)\s*(?:по|в|на|at)?\s*(\d+)\s*[,x× ]\s*(\d+)", low)
    if m:
        kind = m.group(1)
        button = "right" if "прав" in kind or "right" in kind else "left"
        double = "двой" in kind or "double" in kind
        return [act("click", f"{'Двойной ' if double else ''}{'правый ' if button == 'right' else ''}клик в ({m.group(2)}, {m.group(3)})",
                    "input", x=int(m.group(2)), y=int(m.group(3)), button=button, double=double)]

    m = re.match(r"^(?:наведи|подвинь курсор|подвинь мышь|переведи курсор|move)\s*(?:на|в|to)?\s*(\d+)\s*[,x× ]\s*(\d+)", low)
    if m:
        return [act("move", f"Курсор в ({m.group(1)}, {m.group(2)})", "input", x=int(m.group(1)), y=int(m.group(2)))]

    m = re.match(r"^(?:напечатай|напиши текст|введи|набери|type)\s*:?\s*(.+)$", t, re.I | re.S)
    if m:
        return [act("type", f"Напечатать: {m.group(1)[:60]}", "input", text=m.group(1))]

    m = re.match(r"^(?:нажми|press|клавиша)\s+(.+)$", low)
    if m:
        return [act("key", f"Нажать {m.group(1)}", "input", combo=m.group(1).strip(" ."))]

    if re.match(r"^(?:где курсор|позиция курсора|cursor)", low):
        return [act("cursor", "Где сейчас курсор", None, "safe")]
    if re.match(r"^(?:размер экрана|разрешение экрана|screen)", low):
        return [act("screen", "Размер экрана", None, "safe")]
    if re.match(r"^(?:сделай\s+|сними\s+|сфоткай\s+)?(?:скрин(?:шот)?|снимок экрана|screenshot|сфотай экран|сними экран)", low):
        return [act("screenshot", "Сделать скриншот экрана", "input")]

    m = re.match(r"^(?:подожди|wait|пауза)\s*(\d+(?:[.,]\d+)?)?", low)
    if m:
        sec = float((m.group(1) or "1").replace(",", "."))
        return [act("wait", f"Подождать {sec:g} сек", None, "safe", seconds=min(sec, 30))]

    m = re.match(r"^(?:открой|запусти|open|launch|start)\s+(.+)$", t, re.I)
    if m:
        target = m.group(1).strip(" .!")
        key = normalize(target)
        if key in SITES:
            return [act("open", f"Открыть {target}", "apps", target=SITES[key])]
        if re.match(r"^(https?://|www\.)", target) or re.match(r"^[\w-]+\.(com|ru|uz|org|net|io|dev|ai)(/.*)?$", target):
            url = target if target.startswith("http") else "https://" + target
            return [act("open", f"Открыть сайт {url}", "apps", target=url)]
        if key in APPS:
            return [app_open_action(f"Открыть {target}", APPS[key])]
        if re.match(r"^[a-z]:\\|^~|^\.", target, re.I) or os.path.exists(_resolve(con, target)):
            path = _resolve(con, target)
            return [act("open", f"Открыть {path}", "apps", target=f'"{path}"')]
        return [act("open", f"Запустить «{target}»", "apps", target=target)]

    return None


def parse(con, text, depth=0):
    actions, unknown = [], []
    for step in split_steps(text):
        acts = parse_one(con, step) if depth < 3 else None
        if acts is None:
            unknown.append(step)
        else:
            actions.extend(acts)
    return {"actions": actions, "unknown": unknown}


HELP = """Я понимаю такие команды (можно цепочкой через «затем» или «;»):
• открой блокнот / открой github / открой C:\\Users
• выполни <команда>: например, выполни git status
• установи python / node / git / vscode / docker / cursor…
• создай проект python|flask|html|node|react <имя>
• создай файл notes.txt: текст · создай папку test · покажи файлы · прочитай файл main.py
• перейди в <папка>
• кликни 500 300 · двойной клик 500 300 · наведи 800 400
• напечатай Привет мир · нажми ctrl+s · нажми win+r
• где курсор · размер экрана · сделай скриншот · подожди 2
• научи: собери проект => выполни npm run build"""


# ---------- выполнение ----------
def run_action(con, a):
    t = a["type"]
    if t == "say":
        return True, a["desc"]
    if t == "macro_save":
        con.execute("INSERT INTO macros(phrase, command, created_at) VALUES(?, ?, ?) "
                    "ON CONFLICT(phrase) DO UPDATE SET command=excluded.command",
                    (normalize(a["phrase"]).strip(), a["command"], time.time()))
        con.commit()
        return True, f"Запомнил. Теперь «{a['phrase']}» = {a['command']}"
    if t == "shell":
        cwd = a.get("cwd") or db.get_setting(con, "code_cwd") or workspace(con)
        os.makedirs(cwd, exist_ok=True)
        timeout = 1800 if re.search(r"\b(winget|npm|pip|choco)\b", a["cmd"], re.I) else 180
        p = subprocess.run(f'chcp 65001 >nul & {a["cmd"]}', shell=True, cwd=cwd, capture_output=True,
                           timeout=timeout, encoding="utf-8", errors="replace", creationflags=0x08000000)
        out = ((p.stdout or "") + (p.stderr or "")).strip()
        if a.get("hint"):
            out += "\n\n" + a["hint"]
        return p.returncode == 0, (out[-6000:] or "(нет вывода)") + f"\n[код выхода {p.returncode}]"
    if t == "install":
        cmd = (f'winget install --id {a["pkg"]} -e --silent '
               f'--accept-package-agreements --accept-source-agreements')
        return run_action(con, dict(type="shell", cmd=cmd))
    if t == "open":
        if a.get("argv"):  # реальный .exe (VS Code, Cursor и т.п.) — без окна терминала
            subprocess.Popen(a["argv"], creationflags=0x00000008)  # DETACHED_PROCESS
            name = os.path.basename(a["argv"][0])
            return True, f"Открыто: {name}" + (f" ({a['argv'][1]})" if len(a["argv"]) > 1 else "")
        subprocess.Popen(f'start "" {a["target"]}', shell=True, creationflags=0x08000000)
        return True, f"Открыто: {a['target']}"
    if t in ("move", "click", "type", "key", "cursor", "screen"):
        from . import input_ctl as ic
        if t == "move":
            ic.move(a["x"], a["y"])
            return True, f"Курсор в ({a['x']}, {a['y']})"
        if t == "click":
            ic.click(a["x"], a["y"], a.get("button", "left"), a.get("double", False))
            return True, a["desc"]
        if t == "type":
            ic.type_text(a["text"])
            return True, f"Напечатано {len(a['text'])} символов"
        if t == "key":
            ic.press(a["combo"])
            return True, f"Нажато {a['combo']}"
        if t == "cursor":
            return True, "Курсор: x={}, y={}".format(*ic.cursor_pos())
        if t == "screen":
            return True, "Экран: {}×{}".format(*ic.screen_size())
    if t == "mkdir":
        os.makedirs(a["path"], exist_ok=True)
        return True, f"Папка готова: {a['path']}"
    if t == "write_file":
        os.makedirs(os.path.dirname(a["path"]), exist_ok=True)
        with open(a["path"], "w", encoding="utf-8") as f:
            f.write(a.get("content", ""))
        return True, f"Записан файл {a['path']} ({len(a.get('content', ''))} символов)"
    if t == "read_file":
        with open(a["path"], "r", encoding="utf-8", errors="replace") as f:
            data = f.read(20000)
        return True, data or "(пустой файл)"
    if t == "list_dir":
        items = sorted(os.listdir(a["path"]), key=lambda n: (not os.path.isdir(os.path.join(a["path"], n)), n.lower()))
        return True, "\n".join(("📁 " if os.path.isdir(os.path.join(a["path"], n)) else "📄 ") + n for n in items[:300]) or "(пусто)"
    if t == "cd":
        if not os.path.isdir(a["path"]):
            return False, f"Нет такой папки: {a['path']}"
        db.set_setting(con, "code_cwd", a["path"])
        return True, f"Рабочая папка: {a['path']}"
    if t == "screenshot":
        from .config import DATA_DIR
        folder = os.path.join(DATA_DIR, "screenshots")
        os.makedirs(folder, exist_ok=True)
        fn = os.path.join(folder, "shot-" + time.strftime("%Y%m%d-%H%M%S") + ".png")
        ps = ("Add-Type -AssemblyName System.Windows.Forms,System.Drawing;"
              "$b=[System.Windows.Forms.SystemInformation]::VirtualScreen;"
              "$bmp=New-Object System.Drawing.Bitmap $b.Width,$b.Height;"
              "$g=[System.Drawing.Graphics]::FromImage($bmp);"
              "$g.CopyFromScreen($b.X,$b.Y,0,0,$bmp.Size);"
              f"$bmp.Save('{fn}',[System.Drawing.Imaging.ImageFormat]::Png);$g.Dispose();$bmp.Dispose()")
        p = subprocess.run(["powershell", "-NoProfile", "-STA", "-Command", ps], capture_output=True,
                           text=True, timeout=30, creationflags=0x08000000)
        if os.path.exists(fn):
            subprocess.Popen(f'start "" "{fn}"', shell=True, creationflags=0x08000000)  # открыть просмотр
            return True, f"Скриншот сохранён и открыт:\n{fn}"
        return False, "Не удалось сделать скриншот: " + ((p.stderr or p.stdout or "").strip()[:400] or "нет вывода")
    if t == "wait":
        time.sleep(a["seconds"])
        return True, f"Подождал {a['seconds']:g} сек"
    return False, f"Неизвестное действие {t}"


def needs_confirm(con, a):
    """True — нужна кнопка «Выполнить». None/строка — действие запрещено правами."""
    perms = set(filter(None, (db.get_setting(con, "code_perms") or "").split(",")))
    if a.get("perm") and a["perm"] not in perms:
        return f"нет права «{PERMS[a['perm']]}»"
    if a["risk"] == "safe":
        return False
    if a["risk"] == "danger":
        return True
    return db.get_setting(con, "code_mode") != "auto"

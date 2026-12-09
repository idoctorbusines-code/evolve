"""Локальный сервер Evolve AI: http://127.0.0.1:8765

  /admin  — админ-панель (статистика, журнал обучения, знания, настройки)
  /train  — обучающая площадка (учить ИИ, оценивать ответы, давать темы)
  /api/*  — JSON API

Внутри работает планировщик: каждые N минут (по умолчанию 60) запускает
цикл самообучения из core/learner.py.
"""
import json
import os
import secrets
import sys
import threading
import time
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import hashlib
import hmac

from core import accounts, agent, backup_usb, consent, db, learner, persist, screen, vision  # noqa: E402
from core.brain import Brain  # noqa: E402
from core.config import DATA_DIR, DB_PATH, DOMAIN, HOST, LOG_PATH, PORT, PORT2, WEB_DIR  # noqa: E402

PORT = int(os.environ.get("EVOLVE_PORT") or os.environ.get("PORT") or PORT)  # облачные хостинги задают свой порт
os.makedirs(DATA_DIR, exist_ok=True)
if sys.stdout is None or sys.executable.lower().endswith("pythonw.exe"):  # скрытый запуск — пишем лог в файл
    sys.stdout = sys.stderr = open(LOG_PATH, "a", encoding="utf-8", buffering=1)


def log(msg):
    print(time.strftime("[%Y-%m-%d %H:%M:%S]"), msg, flush=True)


persist.restore(DB_PATH)   # вернуть сохранённую память (в облаке), до загрузки мозга
BRAIN = Brain()
persist.start_autobackup(DB_PATH)  # фоновое сохранение памяти (в облаке)
backup_usb.start_auto_backup()     # авто-копия на флешку (локально, Windows)
STATE = {"learning": False, "started_at": time.time()}
EDITABLE_SETTINGS = {"bot_name", "learn_interval_min", "internet_enabled", "wiki_lang",
                     "min_confidence", "topics_per_cycle", "explore_random", "user_daily_limit"}
DELETABLE = {"knowledge", "qa", "unknown", "topics", "conversations", "macros"}
# Секрет, который знают только наши страницы: без него чужой сайт в браузере
# не сможет отправить команды на localhost (защита Evolve Code).
TOKEN = secrets.token_urlsafe(24)
_HOSTS = ["127.0.0.1", "localhost", DOMAIN]
ALLOWED_HOSTS = {f"{h}:{p}" for h in _HOSTS for p in (PORT, PORT2)} | set(_HOSTS)
LOCAL_IPS = {"127.0.0.1", "::1", "::ffff:127.0.0.1"}

# Необязательный пароль для публичного сервера. Задаётся переменной окружения
# EVOLVE_PASSWORD (или файлом data/password.txt). Если не задан — вход свободный (локально).
# На облачном хостинге (задан $PORT) или при EVOLVE_HOST — слушаем 0.0.0.0.
BIND_HOST = os.environ.get("EVOLVE_HOST") or ("0.0.0.0" if os.environ.get("PORT") else HOST)
PUBLIC = BIND_HOST not in ("127.0.0.1", "localhost") or bool(os.environ.get("PORT"))
EXTRA_DOMAIN = os.environ.get("EVOLVE_DOMAIN", "").strip().lower()  # напр. myai.duckdns.org
if EXTRA_DOMAIN:
    ALLOWED_HOSTS |= {EXTRA_DOMAIN, f"{EXTRA_DOMAIN}:{PORT}", f"{EXTRA_DOMAIN}:{PORT2}"}
# Пускать любой Host: публичный сервер без заданного домена, или через туннель (EVOLVE_ALLOW_ANY_HOST=1).
ALLOW_ANY_HOST = (PUBLIC and not EXTRA_DOMAIN) or os.environ.get("EVOLVE_ALLOW_ANY_HOST") == "1"
PASSWORD_HASH = None
AUTH_SECRET = ""


def _load_auth():
    global PASSWORD_HASH, AUTH_SECRET
    pw = os.environ.get("EVOLVE_PASSWORD", "")
    pf = os.path.join(DATA_DIR, "password.txt")
    if not pw and os.path.exists(pf):
        pw = open(pf, encoding="utf-8").read().strip()
    PASSWORD_HASH = hashlib.sha256(pw.encode()).hexdigest() if pw else None
    sp = os.path.join(DATA_DIR, "secret.txt")
    if os.path.exists(sp):
        AUTH_SECRET = open(sp, encoding="utf-8").read().strip()
    else:
        AUTH_SECRET = secrets.token_hex(32)
        with open(sp, "w", encoding="utf-8") as f:
            f.write(AUTH_SECRET)


def _auth_cookie():
    return hmac.new(AUTH_SECRET.encode(), (PASSWORD_HASH or "").encode(), hashlib.sha256).hexdigest()


_load_auth()
PAGES = {"/": "chat.html", "/chat": "chat.html", "/admin": "admin.html", "/train": "train.html", "/login": "login.html"}
# Публичные статические файлы из web/ (иконки, PWA-манифест) — чтобы Evolve ставился как приложение на iPhone.
STATIC_EXT = {".png": "image/png", ".webmanifest": "application/manifest+json", ".ico": "image/x-icon",
              ".svg": "image/svg+xml", ".json": "application/json", ".webp": "image/webp", ".txt": "text/plain"}
# API, доступные любому вошедшему пользователю; остальное /api/* — только владельцу.
USER_API = {"/api/stats", "/api/chat", "/api/chats", "/api/chat_messages",
            "/api/chats/delete", "/api/chats/rename", "/api/feedback", "/api/me",
            "/api/models", "/api/apex/status", "/api/apex/complete", "/api/status", "/api/learn_image",
            "/api/learn_file", "/api/simpler", "/api/related", "/api/know_search"}
CODE_LOCK = threading.Lock()


def rows(con, sql, args=()):
    return [dict(r) for r in con.execute(sql, args)]


def learn(trigger):
    STATE["learning"] = True
    try:
        log(f"цикл обучения ({trigger})...")
        res = learner.run_cycle(BRAIN, trigger)
        log(f"цикл завершён: {res.get('added', 0)} новых фрагментов, решено {res.get('resolved', 0)}")
        persist.backup(DB_PATH)  # сохранить свежевыученное (в облаке)
        return res
    except Exception:
        log("ошибка цикла обучения:\n" + traceback.format_exc())
        return {"ok": False, "error": "ошибка цикла, см. data/server.log"}
    finally:
        STATE["learning"] = False


def next_run_at(con):
    s = db.get_settings(con)
    return float(s.get("last_learn_at") or 0) + float(s.get("learn_interval_min") or 60) * 60


def scheduler():
    con = db.connect()
    time.sleep(15)  # дать компьютеру загрузиться
    while True:
        try:
            if time.time() >= next_run_at(con) and not STATE["learning"]:
                learn("auto")
        except Exception:
            log("ошибка планировщика:\n" + traceback.format_exc())
        time.sleep(20)


def keepalive():
    """Сервер сам себя будит (пингует свой публичный адрес), чтобы бесплатный Render
    не засыпал — тогда «учитель» работает 24/7, даже когда на сайте никого нет."""
    import urllib.request
    url = os.environ.get("RENDER_EXTERNAL_URL")   # Render задаёт это сам; локально пусто → не нужно
    if not url:
        return
    url = url.rstrip("/") + "/ping"
    while True:
        time.sleep(600)   # каждые 10 минут (меньше 15-мин таймаута сна)
        try:
            urllib.request.urlopen(url, timeout=20).read()
        except Exception:
            pass


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _send(self, code, body, ctype="application/json; charset=utf-8", cookie=None):
        if not isinstance(body, (bytes, bytearray)):
            body = json.dumps(body, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        if cookie:
            self.send_header("Set-Cookie", cookie)
        self.end_headers()
        self.wfile.write(body)

    def _is_local_host(self):
        # Запрос пришёл на локальный адрес (с этого же ПК), а не из интернета/туннеля.
        h = (self.headers.get("Host") or "").lower().split(":")[0]
        return h in ("127.0.0.1", "localhost", DOMAIN)

    def _cookie(self, name):
        for part in (self.headers.get("Cookie") or "").split(";"):
            part = part.strip()
            if part.startswith(name + "="):
                return part[len(name) + 1:]
        return None

    def _current_user(self):
        """Текущий пользователь: по cookie-сессии; локально — автоматически владелец."""
        con = db.connect()
        try:
            user = accounts.user_from_session(con, self._cookie("ev_sess"))
            if not user and self._is_local_host():
                user = accounts.ensure_local_owner(con)
            return user
        finally:
            con.close()

    def _owner_only(self, path):
        if not path.startswith("/api/"):
            return False
        if path in USER_API or path.startswith("/api/code/") or path.startswith("/api/account"):
            return False
        return True

    def _account(self, con, path):
        d = self._body()
        if path == "/api/account/logout":
            return self._send(200, {"ok": True}, cookie="ev_sess=; Path=/; Max-Age=0")
        username, password = d.get("username"), d.get("password")
        if path == "/api/account/register":
            is_owner = bool(accounts.owner_code()) and d.get("owner_code") == accounts.owner_code()
            user, err = accounts.create_user(con, username, password, is_owner=is_owner)
            if err:
                return self._send(200, {"ok": False, "error": err})
            log(f"новый аккаунт: {user['username']} ({user['role']})")
        else:
            user = accounts.check_login(con, username, password)
            if not user:
                return self._send(200, {"ok": False, "error": "Неверный логин или пароль"})
        tok = accounts.make_session(con, user["id"])
        return self._send(200, {"ok": True, "user": accounts.public_user(user)},
                          cookie=f"ev_sess={tok}; Path=/; Max-Age=2592000; SameSite=Lax; HttpOnly")

    def _page(self, name):
        with open(os.path.join(WEB_DIR, name), "rb") as f:
            html = f.read().replace(b"__EVOLVE_TOKEN__", TOKEN.encode())
        self._send(200, html, "text/html; charset=utf-8")

    def _body(self):
        n = int(self.headers.get("Content-Length") or 0)
        return json.loads(self.rfile.read(n).decode("utf-8") or "{}") if n else {}

    def _host_ok(self):
        if ALLOW_ANY_HOST:
            return True
        if self.headers.get("Host", "").lower() not in ALLOWED_HOSTS:  # защита от DNS-rebinding
            self._send(403, {"error": "forbidden host"})
            return False
        return True

    def _code_local_ok(self, path):
        # Управление компьютером (Evolve Code) по сети — только если его явно включили
        # в настройках на самом ПК. Тогда каждое действие всё равно подтверждается окном на ПК.
        if path.startswith("/api/code/") and self.client_address[0] not in LOCAL_IPS:
            con = db.connect()
            allow = db.get_setting(con, "code_remote") == "1"
            con.close()
            if not allow:
                self._send(403, {"error": "Evolve Code по сети выключен. Включи его в настройках Evolve Code "
                                          "на самом компьютере (там же появится окно согласия)."})
                return False
        return True

    def do_GET(self):
        u = urlparse(self.path)
        q = {k: v[0] for k, v in parse_qs(u.query).items()}
        if not self._host_ok() or not self._code_local_ok(u.path):
            return
        if u.path == "/ping":          # «будильник» (keep-alive), публично, без авторизации
            return self._send(200, b"ok", "text/plain")
        if u.path in ("/favicon.ico", "/evolve.ico") and os.path.exists(os.path.join(WEB_DIR, "evolve.ico")):
            with open(os.path.join(WEB_DIR, "evolve.ico"), "rb") as f:
                return self._send(200, f.read(), "image/x-icon")
        name = os.path.basename(u.path)            # публичные статические файлы (иконки, манифест PWA)
        ext = os.path.splitext(name)[1].lower()
        if ext in STATIC_EXT and name == u.path.strip("/") and os.path.isfile(os.path.join(WEB_DIR, name)):
            with open(os.path.join(WEB_DIR, name), "rb") as f:
                return self._send(200, f.read(), STATIC_EXT[ext])
        self.user = self._current_user()
        if u.path != "/login":                       # вход свободен; остальное — после авторизации
            if not self.user:
                if u.path.startswith("/api/"):
                    return self._send(401, {"error": "login"})
                return self._page("login.html")
            if u.path in ("/admin", "/train") and self.user["role"] != "owner":
                return self._page("chat.html")       # не владелец → в чат
            if self._owner_only(u.path) and self.user["role"] != "owner":
                return self._send(403, {"error": "только для владельца"})
        if u.path == "/api/screen":        # живой экран — только владелец и только локально
            if not self._is_local_host():
                return self._send(403, {"error": "живой экран доступен только на этом компьютере"})
            png = screen.capture_png()
            if not png:
                return self._send(503, {"error": "экран недоступен"})
            return self._send(200, png, "image/png")
        try:
            if u.path in PAGES:
                return self._page(PAGES[u.path])
            con = db.connect()
            try:
                return self._send(200, self.api_get(con, u.path, q))
            finally:
                con.close()
        except KeyError:
            self._send(404, {"error": "not found"})
        except Exception as e:
            log(traceback.format_exc())
            self._send(500, {"error": str(e)})

    def api_get(self, con, path, q):
        limit = min(int(q.get("limit", 50)), 500)
        offset = int(q.get("offset", 0))
        if path == "/api/stats":
            c = lambda sql: con.execute(sql).fetchone()[0]  # noqa: E731
            last = con.execute("SELECT * FROM learning_log ORDER BY id DESC LIMIT 1").fetchone()
            rated = con.execute("SELECT COUNT(*), SUM(rating>0) FROM conversations WHERE rating IS NOT NULL").fetchone()
            return {
                "knowledge": c("SELECT COUNT(*) FROM knowledge"),
                "articles": c("SELECT COUNT(DISTINCT title) FROM knowledge"),
                "qa": c("SELECT COUNT(*) FROM qa"),
                "conversations": c("SELECT COUNT(*) FROM conversations"),
                "unknown_open": c("SELECT COUNT(*) FROM unknown WHERE resolved=0"),
                "unknown_resolved": c("SELECT COUNT(*) FROM unknown WHERE resolved=1"),
                "topics_queued": c("SELECT COUNT(*) FROM topics WHERE status='queued'"),
                "cycles": c("SELECT COUNT(*) FROM learning_log"),
                "rated": rated[0] or 0, "liked": rated[1] or 0,
                "avg_conf": con.execute("SELECT AVG(confidence) FROM (SELECT confidence FROM conversations "
                                        "ORDER BY id DESC LIMIT 100)").fetchone()[0],
                "last_cycle": dict(last) if last else None,
                "next_run_at": next_run_at(con),
                "learning": STATE["learning"],
                "uptime": time.time() - STATE["started_at"],
                "weights": BRAIN.weights,
                "db_size": os.path.getsize(os.path.join(DATA_DIR, "brain.db")),
                "now": time.time(),
            }
        if path == "/api/logs":
            return rows(con, "SELECT * FROM learning_log ORDER BY id DESC LIMIT ? OFFSET ?", (limit, offset))
        if path == "/api/conversations":
            return rows(con, "SELECT id, question, answer, confidence, kind, rating, channel, created_at "
                             "FROM conversations ORDER BY id DESC LIMIT ? OFFSET ?", (limit, offset))
        if path == "/api/unknown":
            only_open = q.get("open", "1") == "1"
            return rows(con, "SELECT * FROM unknown " + ("WHERE resolved=0 " if only_open else "") +
                        "ORDER BY times DESC, id DESC LIMIT ? OFFSET ?", (limit, offset))
        if path == "/api/knowledge":
            s = f"%{q.get('q', '')}%"
            return rows(con, "SELECT id, source, title, text, url, score, uses, created_at FROM knowledge "
                             "WHERE title LIKE ? OR text LIKE ? ORDER BY id DESC LIMIT ? OFFSET ?",
                        (s, s, limit, offset))
        if path == "/api/qa":
            return rows(con, "SELECT * FROM qa ORDER BY id DESC LIMIT ? OFFSET ?", (limit, offset))
        if path == "/api/topics":
            return rows(con, "SELECT * FROM topics ORDER BY id DESC LIMIT ? OFFSET ?", (limit, offset))
        if path == "/api/settings":
            return db.get_settings(con)
        if path == "/api/me":
            return {"user": accounts.public_user(self.user), "owner_code_set": bool(accounts.owner_code())}
        if path == "/api/models":
            owner = self.user["role"] == "owner"
            apex = owner or self._apex_ok(con, self.user["id"])
            lim = int(db.get_setting(con, "user_daily_limit") or 150)
            kn = con.execute("SELECT COUNT(*) FROM knowledge").fetchone()[0]
            level = 1 + kn // 50000           # версия растёт: 50000 знаний = 2.0, 100000 = 3.0 …
            return {"models": [
                {"id": "evolve1", "name": f"Evolve {level}.0", "desc": "Умный помощник: общение, знания, счёт", "locked": False},
                {"id": "online", "name": "Evolve Online", "desc": "Ищет свежую информацию в интернете", "locked": False},
                {"id": "max", "name": "Evolve Max", "desc": "Отвечает глубже и смелее", "locked": False},
                {"id": "apex", "name": "Evolve Apex", "desc": "Эксклюзив — после испытаний", "locked": not apex},
                {"id": "astra", "name": "Evolve Astra", "desc": "Личная модель владельца — максимум глубины", "locked": not owner, "special": True}],
                "apex": apex, "owner": owner, "limit": lim,
                "used": 0 if owner else self._usage_today(con, self.user["id"]),
                "knowledge": kn, "level": level, "next_level_at": level * 50000}
        if path == "/api/related":        # похожие вопросы (новая фича)
            return {"related": BRAIN.related(q.get("q", ""), 3)}
        if path == "/api/know_search":    # «что ты знаешь?» — поиск по базе знаний (новая фича)
            return {"titles": BRAIN.search_titles(q.get("q", ""), 14)}
        if path == "/api/apex/status":
            f = self._user_flags(con, self.user["id"])
            steps = f.get("apex_steps", {})
            owner = self.user["role"] == "owner"
            return {"unlocked": owner or bool(f.get("apex")),
                    "steps": [
                        {"id": "pioneer", "name": "Evolve Pioneer", "desc": "Регистрация и знакомство с платформой", "done": True},
                        {"id": "knowledge", "name": "Knowledge Challenge", "desc": "Ответь на вопрос-испытание", "done": bool(steps.get("knowledge"))},
                        {"id": "developer", "name": "Developer Challenge", "desc": "Пришли фрагмент кода", "done": bool(steps.get("developer"))},
                        {"id": "founder", "name": "Founder Approval", "desc": "Одобрение владельца", "done": bool(steps.get("founder"))}]}
        if path == "/api/status":
            return {"ok": True, "learning": STATE["learning"], "uptime": time.time() - STATE["started_at"],
                    "knowledge": con.execute("SELECT COUNT(*) FROM knowledge").fetchone()[0],
                    "users": con.execute("SELECT COUNT(*) FROM users").fetchone()[0]}
        if path == "/api/users":   # только владелец (гейт в do_GET)
            return rows(con, "SELECT id, username, role, created_at, last_seen, "
                             "(SELECT COUNT(*) FROM chats WHERE chats.user_id=users.id) chats FROM users ORDER BY id")
        uid = self.user["id"]
        if path == "/api/chats":
            return rows(con, "SELECT * FROM chats WHERE user_id=? ORDER BY updated_at DESC LIMIT 200", (uid,))
        if path == "/api/chat_messages":
            if not con.execute("SELECT 1 FROM chats WHERE id=? AND user_id=?",
                               (int(q["chat_id"]), uid)).fetchone():
                return []   # чужой чат не показываем
            out = []
            for r in rows(con, "SELECT id, question, answer, confidence, kind, rating, channel, created_at "
                               "FROM conversations WHERE chat_id=? ORDER BY id", (int(q["chat_id"]),)):
                if r["channel"] == "code":
                    try:
                        r["plan"] = json.loads(r["answer"])
                    except ValueError:
                        r["plan"] = None
                out.append(r)
            return out
        if path == "/api/code/status":
            s = db.get_settings(con)
            return {"available": consent.available(), "enabled": s.get("code_enabled") == "1",
                    "mode": s.get("code_mode", "ask"), "consent": s.get("code_consent", "computer"),
                    "remote": s.get("code_remote") == "1",
                    "perms": [p for p in (s.get("code_perms") or "").split(",") if p],
                    "perm_list": agent.PERMS, "workspace": agent.workspace(con),
                    "cwd": s.get("code_cwd") or agent.workspace(con), "help": agent.HELP}
        if path == "/api/panel":     # центр управления: задачи + статус (владелец)
            cnt = lambda sql: con.execute(sql).fetchone()[0]  # noqa: E731
            last = con.execute("SELECT question, answer, created_at FROM conversations "
                               "WHERE channel='code' ORDER BY id DESC LIMIT 1").fetchone()
            plan = None
            if last:
                try:
                    p = json.loads(last["answer"])
                    plan = {"text": last["question"], "when": last["created_at"],
                            "actions": [{"title": a.get("title") or a.get("desc") or a.get("type"),
                                         "status": a.get("status")} for a in p.get("actions", [])]}
                except Exception:
                    plan = None
            s = db.get_settings(con)
            return {
                "learning": STATE["learning"],
                "knowledge": cnt("SELECT COUNT(*) FROM knowledge"),
                "articles": cnt("SELECT COUNT(DISTINCT title) FROM knowledge"),
                "topics_queued": cnt("SELECT COUNT(*) FROM topics WHERE status='queued'"),
                "unknown_open": cnt("SELECT COUNT(*) FROM unknown WHERE resolved=0"),
                "words_queued": cnt("SELECT COUNT(*) FROM words WHERE status='queued'"),
                "next_run_at": next_run_at(con), "now": time.time(),
                "code_available": consent.available(), "code_enabled": s.get("code_enabled") == "1",
                "screen_available": screen.available(), "screen_local": self._is_local_host(),
                "plan": plan,
            }
        if path == "/api/code/log":
            return rows(con, "SELECT * FROM code_log ORDER BY id DESC LIMIT ?", (limit,))
        if path == "/api/macros":
            return rows(con, "SELECT * FROM macros ORDER BY id DESC")
        if path == "/api/storage":   # владелец: состояние хранилища и флешек
            return backup_usb.status()
        if path == "/api/diag":      # владелец: самодиагностика
            import shutil as _sh
            total, used, free = _sh.disk_usage(DATA_DIR)
            return {"db_ok": os.path.exists(os.path.join(DATA_DIR, "brain.db")),
                    "db_size": os.path.getsize(os.path.join(DATA_DIR, "brain.db")),
                    "disk_free_gb": round(free / 1024**3, 1), "disk_total_gb": round(total / 1024**3, 1),
                    "learning": STATE["learning"], "knowledge": con.execute("SELECT COUNT(*) FROM knowledge").fetchone()[0],
                    "users": con.execute("SELECT COUNT(*) FROM users").fetchone()[0],
                    "usb": backup_usb.removable_drives()}
        raise KeyError(path)

    def do_POST(self):
        u = urlparse(self.path)
        if not self._host_ok() or not self._code_local_ok(u.path):
            return
        origin = self.headers.get("Origin")
        bad_origin = origin and not ALLOW_ANY_HOST and origin.split("//")[-1].lower() not in ALLOWED_HOSTS
        if self.headers.get("X-Evolve-Token") != TOKEN or bad_origin:
            return self._send(403, {"error": "bad token — обнови страницу"})
        if u.path in ("/api/account/register", "/api/account/login", "/api/account/logout"):
            con = db.connect()
            try:
                return self._account(con, u.path)
            finally:
                con.close()
        self.user = self._current_user()
        if not self.user:
            return self._send(401, {"error": "login"})
        if self._owner_only(u.path) and self.user["role"] != "owner":
            return self._send(403, {"error": "только для владельца"})
        try:
            data = self._body()
            con = db.connect()
            try:
                return self._send(200, self.api_post(con, u.path, data))
            finally:
                con.close()
        except KeyError:
            self._send(404, {"error": "not found"})
        except Exception as e:
            log(traceback.format_exc())
            self._send(500, {"error": str(e)})

    def api_post(self, con, path, d):
        uid = self.user["id"]
        if path == "/api/chat":
            return self._chat(con, d)
        if path == "/api/learn_image":   # обучение по фото (OCR)
            if not vision.available():
                return {"ok": False, "answer": "📷 Чтение картинок пока не подключено. Нужен бесплатный OCR "
                        "(Tesseract) — тогда я смогу читать текст с фото: книги, скриншоты, таблички. "
                        "Полное «понимание» картинок требует зрительной модели, а это уже внешний ИИ."}
            try:
                import base64 as _b64
                raw = _b64.b64decode((d.get("image") or "").split(",")[-1])
            except Exception:
                return {"ok": False, "answer": "Не удалось прочитать картинку."}
            txt = vision.read_text(raw)
            if not txt:
                return {"ok": True, "answer": "На картинке я не нашёл текста 🙂 Пока я умею учиться только "
                        "по тексту на фото (страницы, скриншоты)."}
            name = (d.get("name") or f"Фото {time.strftime('%d.%m %H:%M')}")
            n = learner.ingest_article(con, {"title": name, "text": txt, "url": ""}, "image", trust=0.8)
            BRAIN.reload()
            return {"ok": True, "learned": n, "answer": f"📷 Прочитал текст с картинки и запомнил ({n} фрагм.):\n\n{txt[:900]}"}
        if path == "/api/simpler":       # «объясни проще» — короткий ответ (новая фича)
            s = BRAIN.simpler((d.get("q") or "").strip())
            return {"ok": bool(s), "answer": s or "Пока не могу сказать короче — я ещё учусь этой теме 🙂"}
        if path == "/api/learn_file":     # обучение по текстовому файлу .txt/.md (новая фича)
            text = (d.get("text") or "").strip()
            if len(text) < 40:
                return {"ok": False, "answer": "Файл пустой или слишком короткий для обучения."}
            name = (d.get("name") or f"Файл {time.strftime('%d.%m %H:%M')}")[:120]
            n = learner.ingest_article(con, {"title": name, "text": text[:60000], "url": ""}, "file", trust=0.8)
            BRAIN.reload()
            if not n:
                return {"ok": True, "answer": "Я прочитал файл, но не нашёл, что можно запомнить (возможно, "
                        "это не связный текст, или всё уже знаю)."}
            return {"ok": True, "learned": n, "answer": f"📄 Выучил из файла «{name}» — {n} новых фрагм. знаний. "
                    "Спроси меня что-нибудь по нему!"}
        if path == "/api/apex/complete":
            step, ans = d.get("step"), (d.get("answer") or "").strip()
            f = self._user_flags(con, uid)
            steps = f.setdefault("apex_steps", {})
            ok = False
            if step == "knowledge":
                ok = ans.replace(" ", "").lower() in ("56", "пятьдесятшесть")
            elif step == "developer":
                ok = len(ans) >= 15 and any(c in ans for c in "(){}=;:")
            if ok:
                steps[step] = True
                if all(steps.get(s) for s in ("knowledge", "developer", "founder")):
                    f["apex"] = True
                self._save_flags(con, uid, f)
            return {"ok": ok, "unlocked": bool(f.get("apex"))}
        if path == "/api/apex/grant":   # владелец одобряет (Founder Approval) — гейт owner-only
            tu = int(d["user_id"])
            f = self._user_flags(con, tu)
            f.setdefault("apex_steps", {})["founder"] = True
            if all(f["apex_steps"].get(s) for s in ("knowledge", "developer", "founder")):
                f["apex"] = True
            self._save_flags(con, tu, f)
            return {"ok": True, "unlocked": bool(f.get("apex"))}
        if path == "/api/storage/backup":   # владелец: копия на флешку
            return backup_usb.backup(d.get("drive") or None)
        if path == "/api/storage/restore":  # владелец: восстановить с флешки
            r = backup_usb.restore(d.get("drive"))
            if r.get("ok"):
                BRAIN.reload()   # подхватить восстановленную базу
            return r
        if path == "/api/chats/delete":
            if con.execute("SELECT 1 FROM chats WHERE id=? AND user_id=?", (int(d["id"]), uid)).fetchone():
                con.execute("DELETE FROM conversations WHERE chat_id=?", (int(d["id"]),))
                con.execute("DELETE FROM chats WHERE id=?", (int(d["id"]),))
                con.commit()
            return {"ok": True}
        if path == "/api/chats/rename":
            con.execute("UPDATE chats SET title=? WHERE id=? AND user_id=?",
                        ((d.get("title") or "Чат")[:80], int(d["id"]), uid))
            con.commit()
            return {"ok": True}
        if path.startswith("/api/code/"):
            return self.api_code(con, path, d)
        if path == "/api/feedback":
            return {"ok": BRAIN.feedback(int(d["id"]), int(d["rating"]))}
        if path == "/api/teach":
            ok = BRAIN.teach(d.get("question"), d.get("answer"))
            if ok and d.get("unknown_id"):
                con.execute("UPDATE unknown SET resolved=1 WHERE id=?", (int(d["unknown_id"]),))
                con.commit()
            return {"ok": ok}
        if path == "/api/topic":
            t = (d.get("topic") or "").strip()
            if not t:
                return {"ok": False}
            con.execute("INSERT OR IGNORE INTO topics(topic, created_at) VALUES(?, ?)", (t, time.time()))
            con.execute("UPDATE topics SET status='queued' WHERE topic=?", (t,))
            con.commit()
            return {"ok": True}
        if path == "/api/learn_now":
            if STATE["learning"]:
                return {"ok": False, "error": "Цикл обучения уже идёт"}
            threading.Thread(target=learn, args=("manual",), daemon=True).start()
            return {"ok": True}
        if path == "/api/settings":
            for k, v in d.items():
                if k in EDITABLE_SETTINGS:
                    db.set_setting(con, k, v)
            db.bump_version(con)
            return {"ok": True}
        if path == "/api/add_knowledge":
            title, text = (d.get("title") or "Вручную").strip(), (d.get("text") or "").strip()
            if not text:
                return {"ok": False}
            chunks = learner.chunk_article(text) or [text]
            con.executemany("INSERT INTO knowledge(source, title, text, created_at) VALUES('manual', ?, ?, ?)",
                            [(title, c, time.time()) for c in chunks])
            con.commit()
            db.bump_version(con)
            return {"ok": True, "chunks": len(chunks)}
        if path == "/api/delete":
            table = d.get("table")
            if table not in DELETABLE:
                return {"ok": False}
            con.execute(f"DELETE FROM {table} WHERE id=?", (int(d["id"]),))
            con.commit()
            db.bump_version(con)
            return {"ok": True}
        if path == "/api/reset_weights":
            BRAIN.reset_weights()
            BRAIN.reload()
            return {"ok": True}
        raise KeyError(path)

    # ---------- чаты ----------
    # ---------- модели, лимиты, Apex ----------
    def _apex_ok(self, con, uid):
        row = con.execute("SELECT settings FROM users WHERE id=?", (uid,)).fetchone()
        try:
            return bool(json.loads(row["settings"] or "{}").get("apex"))
        except Exception:
            return False

    def _user_flags(self, con, uid):
        row = con.execute("SELECT settings FROM users WHERE id=?", (uid,)).fetchone()
        try:
            return json.loads(row["settings"] or "{}")
        except Exception:
            return {}

    def _save_flags(self, con, uid, flags):
        con.execute("UPDATE users SET settings=? WHERE id=?", (json.dumps(flags), uid))
        con.commit()

    def _usage_today(self, con, uid):
        return con.execute("SELECT COUNT(*) FROM conversations WHERE user_id=? AND created_at>?",
                           (uid, time.time() - 86400)).fetchone()[0]

    def _chat(self, con, d):
        uid, owner = self.user["id"], self.user["role"] == "owner"
        model = d.get("model", "evolve1")
        mode = d.get("mode", "friendly")
        if not owner:                                    # лимит обычных пользователей
            lim = int(db.get_setting(con, "user_daily_limit") or 150)
            if self._usage_today(con, uid) >= lim:
                return {"id": None, "limited": True, "confidence": 1,
                        "answer": f"На сегодня достигнут лимит запросов ({lim}). Он сбросится через сутки, "
                                  "или попроси владельца поднять его в Control Center."}
        if model == "astra" and not owner:
            model = "max"                                # Astra — только для владельца
        if model == "apex" and not owner and not self._apex_ok(con, uid):
            model = "max"                                # Apex не разблокирован → используем Max
        q = d.get("q", "")
        channel = d.get("channel", "chat")
        chat_id = self._ensure_chat(con, d.get("chat_id"), q, "chat", uid) if channel == "chat" else None
        searched = False
        if model == "online":                            # реальный поиск в интернете под запрос
            try:
                learner.study_live(con, q, db.get_setting(con, "wiki_lang") or "ru")
                BRAIN.reload()
                searched = True
            except Exception:
                pass
        res = BRAIN.answer(q, channel=channel, chat_id=chat_id, user_id=uid, model=model, mode=mode)
        res["chat_id"] = chat_id
        res["searched"] = searched
        res["model"] = model
        return res

    def _ensure_chat(self, con, chat_id, first_msg, mode, user_id=None):
        now = time.time()
        if chat_id and con.execute("SELECT 1 FROM chats WHERE id=? AND (user_id=? OR user_id IS NULL)",
                                   (int(chat_id), user_id)).fetchone():
            con.execute("UPDATE chats SET updated_at=? WHERE id=?", (now, int(chat_id)))
            con.commit()
            return int(chat_id)
        title = (first_msg or "Новый чат").strip().replace("\n", " ")
        title = title[:42] + ("…" if len(title) > 42 else "")
        cur = con.execute("INSERT INTO chats(title, mode, user_id, created_at, updated_at) VALUES(?,?,?,?,?)",
                          (title, mode, user_id, now, now))
        con.commit()
        return cur.lastrowid

    # ---------- Evolve Code ----------
    def api_code(self, con, path, d):
        if not consent.available():  # нет локального компьютера (например, облачный Linux-сервер)
            return {"unavailable": True,
                    "error": "Evolve Code работает только на компьютере с Windows, где запущен сам Evolve, "
                             "а не на публичном сервере."}
        if path == "/api/code/permissions":
            perms = [p for p in d.get("perms", []) if p in agent.PERMS]
            db.set_setting(con, "code_enabled", "1" if d.get("enabled") and perms else "0")
            db.set_setting(con, "code_perms", ",".join(perms))
            db.set_setting(con, "code_mode", "auto" if d.get("mode") == "auto" else "ask")
            db.set_setting(con, "code_consent", "browser" if d.get("consent") == "browser" else "computer")
            db.set_setting(con, "code_remote", "1" if d.get("remote") else "0")
            if d.get("workspace"):
                db.set_setting(con, "code_workspace", d["workspace"])
            log(f"Evolve Code права: enabled={bool(perms) and bool(d.get('enabled'))} perms={perms} "
                f"consent={d.get('consent')} remote={bool(d.get('remote'))}")
            return {"ok": True}
        if db.get_setting(con, "code_enabled") != "1":
            return {"need_permission": True}
        if path == "/api/code/plan":
            text = (d.get("text") or "").strip()
            chat_id = self._ensure_chat(con, d.get("chat_id"), text, "code")
            parsed = agent.parse(con, text)
            reply = ""
            if not parsed["actions"]:
                if any(w in text.lower() for w in ("помощ", "help", "умеешь", "команды")):
                    reply = agent.HELP
                else:
                    r = BRAIN.think(text)
                    if r["answer"] and r["confidence"] >= r["min_conf"]:
                        reply = r["answer"] + "\n\n(Это не команда для компьютера. Напиши «помощь», чтобы увидеть команды.)"
                    else:
                        reply = "Не понял, что сделать на компьютере 🤔\n\n" + agent.HELP
            elif parsed["unknown"]:
                reply = "Не понял часть: «" + "», «".join(parsed["unknown"]) + "». Остальное могу сделать:"
            native = db.get_setting(con, "code_consent") == "computer"  # окно согласия на самом ПК
            acts = []
            for i, a in enumerate(parsed["actions"]):
                nc = agent.needs_confirm(con, a)
                # В режиме «согласие на компьютере» браузер сам запускает план —
                # подтверждение приходит системным окном на ПК, а не кнопкой в чате.
                confirm_in_browser = (nc is True) and not (native and a["risk"] != "safe")
                a.update(idx=i, status="denied" if isinstance(nc, str) else "pending",
                         confirm=confirm_in_browser, output=nc if isinstance(nc, str) else "")
                acts.append(a)
            plan = {"reply": reply, "actions": acts}
            cur = con.execute("INSERT INTO conversations(question, answer, confidence, kind, channel, chat_id, "
                              "reviewed, created_at) VALUES(?,?,1,'code','code',?,1,?)",
                              (text, json.dumps(plan, ensure_ascii=False), chat_id, time.time()))
            con.commit()
            return {"plan_id": cur.lastrowid, "chat_id": chat_id, **plan}
        if path in ("/api/code/run", "/api/code/skip"):
            with CODE_LOCK:  # одно действие на компьютере за раз
                row = con.execute("SELECT answer, chat_id FROM conversations WHERE id=? AND channel='code'",
                                  (int(d["plan_id"]),)).fetchone()
                if not row:
                    return {"ok": False, "error": "план не найден"}
                plan = json.loads(row["answer"])
                a = plan["actions"][int(d["idx"])]
                if a["status"] != "pending":
                    return {"ok": False, "action": a}
                nc = agent.needs_confirm(con, a)  # права проверяются заново на сервере
                remote = self.client_address[0] not in LOCAL_IPS
                # Окно согласия на самом компьютере — для команд по сети ВСЕГДА, и когда так выбрано в настройках.
                use_native = a["risk"] != "safe" and (remote or db.get_setting(con, "code_consent") == "computer")

                def execute():
                    try:
                        ok, out = agent.run_action(con, a)
                        a["status"], a["output"] = ("done" if ok else "failed"), out
                    except Exception as e:
                        a["status"], a["output"] = "failed", f"{type(e).__name__}: {e}"

                if path == "/api/code/skip":
                    a["status"], a["output"] = "skipped", "пропущено"
                elif isinstance(nc, str):
                    a["status"], a["output"] = "denied", nc
                elif use_native:
                    code = a.get("cmd") or a.get("pkg") or a.get("target") or a.get("path") or a.get("text") or a.get("combo") or ""
                    if consent.ask(a["desc"], code if code and code != a["desc"] else ("Команда из чата по сети" if remote else "")):
                        execute()
                    else:
                        a["status"], a["output"] = "denied", "⛔ Отклонено на компьютере"
                elif nc and not d.get("confirm"):
                    return {"ok": False, "error": "нужно подтверждение", "action": a}
                else:
                    execute()
                con.execute("UPDATE conversations SET answer=? WHERE id=?",
                            (json.dumps(plan, ensure_ascii=False), int(d["plan_id"])))
                con.execute("INSERT INTO code_log(chat_id, action, status, output, created_at) VALUES(?,?,?,?,?)",
                            (row["chat_id"], json.dumps({k: v for k, v in a.items() if k != "output"}, ensure_ascii=False),
                             a["status"], (a["output"] or "")[:4000], time.time()))
                con.commit()
                log(f"Evolve Code: {a['type']} «{a['desc'][:80]}» → {a['status']}")
                return {"ok": a["status"] == "done", "action": a}
        raise KeyError(path)


class Server(ThreadingHTTPServer):
    allow_reuse_address = False  # на Windows иначе можно запустить два сервера на одном порту
    daemon_threads = True


def main():
    _load_auth()
    try:                                 # разовый перевод на обучение каждые 30 минут
        con0 = db.connect()
        if db.get_setting(con0, "learn_interval_min") == "60":
            db.set_setting(con0, "learn_interval_min", "30")
            log("интервал обучения переключён на 30 минут")
        con0.close()
    except Exception:
        pass
    try:
        httpd = Server((BIND_HOST, PORT), Handler)
    except OSError:
        log(f"порт {PORT} занят — сервер уже запущен, выходим")
        return
    # Второй порт (80), чтобы домен открывался красиво: http://evolve.local без :порта.
    try:
        httpd80 = Server((BIND_HOST, PORT2), Handler)
        threading.Thread(target=httpd80.serve_forever, daemon=True).start()
        log(f"домен: http://{DOMAIN}/  (также http://{DOMAIN}:{PORT}/ )")
    except OSError:
        log(f"порт {PORT2} занят — домен будет работать как http://{DOMAIN}:{PORT}/")
    threading.Thread(target=scheduler, daemon=True).start()
    threading.Thread(target=keepalive, daemon=True).start()   # сервер не засыпает → учится 24/7
    if PUBLIC:
        log(f"ПУБЛИЧНЫЙ режим: слушаю {BIND_HOST}:{PORT} (+{PORT2}). "
            f"Пароль: {'задан ✓' if PASSWORD_HASH else 'НЕ ЗАДАН ⚠ (поставь EVOLVE_PASSWORD)'}. "
            f"Evolve Code тут {'доступен' if consent.available() else 'выключен (не Windows)'}.")
    log(f"Evolve AI сервер: http://{HOST}:{PORT}/admin  |  обучение: http://{HOST}:{PORT}/train")
    httpd.serve_forever()


if __name__ == "__main__":
    main()

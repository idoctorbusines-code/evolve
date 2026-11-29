"""Аккаунты ScriptHome Builds: регистрация, вход, сессии, роли.

- пароли хранятся как pbkdf2-хеши с солью (не в открытом виде);
- сессия = подписанный токен в cookie (uid.expiry.подпись);
- роль OWNER выдаётся только при регистрации с секретным кодом владельца
  (EVOLVE_OWNER_CODE), а дальше владелец определяется по сохранённому id/role,
  а НЕ по имени пользователя.
"""
import hashlib
import hmac
import os
import re
import secrets
import time

from . import db

ITER = 120000
USERNAME_RE = re.compile(r"^[A-Za-zА-Яа-яЁё0-9_.-]{2,24}$")


def hash_password(password, salt=None):
    salt = salt or secrets.token_hex(16)
    h = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt.encode(), ITER).hex()
    return salt, h


def verify_password(password, salt, stored):
    calc = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt.encode(), ITER).hex()
    return hmac.compare_digest(calc, stored or "")


def owner_code():
    return os.environ.get("EVOLVE_OWNER_CODE", "")


def create_user(con, username, password, is_owner=False):
    username = (username or "").strip()
    if not USERNAME_RE.match(username):
        return None, "Логин: 2–24 символа, буквы/цифры/._-"
    if not password or len(password) < 4:
        return None, "Пароль не короче 4 символов"
    if con.execute("SELECT 1 FROM users WHERE username=? COLLATE NOCASE", (username,)).fetchone():
        return None, "Такой логин уже занят"
    # первый владелец может быть только один
    role = "owner" if is_owner and not con.execute("SELECT 1 FROM users WHERE role='owner'").fetchone() else "user"
    salt, h = hash_password(password)
    now = time.time()
    cur = con.execute(
        "INSERT INTO users(username, salt, pw, role, created_at, last_seen) VALUES(?,?,?,?,?,?)",
        (username, salt, h, role, now, now))
    con.commit()
    return {"id": cur.lastrowid, "username": username, "role": role}, None


def check_login(con, username, password):
    r = con.execute("SELECT * FROM users WHERE username=? COLLATE NOCASE", ((username or "").strip(),)).fetchone()
    if not r or not verify_password(password, r["salt"], r["pw"]):
        return None
    con.execute("UPDATE users SET last_seen=? WHERE id=?", (time.time(), r["id"]))
    con.commit()
    return dict(r)


def _secret(con):
    s = db.get_setting(con, "session_secret")
    if not s:
        s = secrets.token_hex(32)
        db.set_setting(con, "session_secret", s)
    return s


def make_session(con, uid, days=30):
    exp = int(time.time()) + days * 86400
    msg = f"{uid}.{exp}"
    sig = hmac.new(_secret(con).encode(), msg.encode(), hashlib.sha256).hexdigest()[:32]
    return f"{msg}.{sig}"


def user_from_session(con, token):
    try:
        uid, exp, sig = (token or "").split(".")
        if int(exp) < time.time():
            return None
        good = hmac.new(_secret(con).encode(), f"{uid}.{exp}".encode(), hashlib.sha256).hexdigest()[:32]
        if not hmac.compare_digest(sig, good):
            return None
        r = con.execute("SELECT id, username, role FROM users WHERE id=?", (int(uid),)).fetchone()
        return dict(r) if r else None
    except Exception:
        return None


def ensure_local_owner(con):
    """Локально (на своём ПК) — один владелец без ввода пароля каждый раз."""
    r = con.execute("SELECT id, username, role FROM users WHERE role='owner' ORDER BY id LIMIT 1").fetchone()
    if r:
        return dict(r)
    salt, h = hash_password(secrets.token_hex(8))  # случайный пароль, вход не нужен локально
    now = time.time()
    cur = con.execute("INSERT INTO users(username, salt, pw, role, created_at, last_seen) VALUES(?,?,?,?,?,?)",
                      ("owner", salt, h, "owner", now, now))
    con.commit()
    return {"id": cur.lastrowid, "username": "owner", "role": "owner"}


def public_user(u):
    return {"id": u["id"], "username": u["username"], "role": u["role"]} if u else None

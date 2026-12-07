"""SQLite-база: вся память ИИ живёт здесь (data/brain.db)."""
import os
import sqlite3
import time

from .config import DATA_DIR, DB_PATH, DEFAULT_SETTINGS

SCHEMA = """
CREATE TABLE IF NOT EXISTS settings (
    key   TEXT PRIMARY KEY,
    value TEXT
);
CREATE TABLE IF NOT EXISTS users (               -- аккаунты ScriptHome Builds
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    username   TEXT UNIQUE,
    salt       TEXT,
    pw         TEXT,                              -- pbkdf2-хеш пароля
    role       TEXT DEFAULT 'user',              -- user / owner
    settings   TEXT,
    created_at REAL,
    last_seen  REAL
);
CREATE TABLE IF NOT EXISTS knowledge (          -- фрагменты знаний (из интернета / вручную)
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    source     TEXT NOT NULL,                    -- wikipedia / manual
    title      TEXT,
    text       TEXT NOT NULL,
    url        TEXT,
    trust      REAL DEFAULT 1.0,
    score      REAL DEFAULT 0,                   -- сумма оценок 👍/👎
    uses       INTEGER DEFAULT 0,
    created_at REAL
);
CREATE INDEX IF NOT EXISTS idx_knowledge_title ON knowledge(title);
CREATE TABLE IF NOT EXISTS qa (                  -- пары вопрос-ответ (обучение вручную)
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    question   TEXT NOT NULL,
    answer     TEXT NOT NULL,
    source     TEXT DEFAULT 'user',              -- seed / user
    score      REAL DEFAULT 0,
    created_at REAL
);
CREATE TABLE IF NOT EXISTS conversations (       -- каждый ответ ИИ (для самоанализа)
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    question   TEXT,
    answer     TEXT,
    confidence REAL,
    kind       TEXT,                             -- qa / knowledge / unknown
    ref_id     INTEGER,                          -- id в qa или knowledge
    features   TEXT,                             -- JSON признаков для обучения весов
    rating     INTEGER,                          -- 1 / -1 / NULL
    channel    TEXT,                             -- chat / train / admin
    reviewed   INTEGER DEFAULT 0,
    created_at REAL
);
CREATE TABLE IF NOT EXISTS unknown (             -- вопросы, на которые ИИ не смог ответить
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    question   TEXT UNIQUE,
    times      INTEGER DEFAULT 1,
    attempts   INTEGER DEFAULT 0,
    resolved   INTEGER DEFAULT 0,
    created_at REAL
);
CREATE TABLE IF NOT EXISTS topics (              -- очередь тем на изучение
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    topic      TEXT UNIQUE,
    status     TEXT DEFAULT 'queued',            -- queued / done / failed
    added      INTEGER DEFAULT 0,
    lang       TEXT DEFAULT 'ru',
    prio       INTEGER DEFAULT 5,                -- меньше = важнее (учебный план = 0)
    created_at REAL
);
CREATE TABLE IF NOT EXISTS words (               -- очередь слов для словаря (Wiktionary)
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    word       TEXT UNIQUE,
    lang       TEXT DEFAULT 'ru',
    status     TEXT DEFAULT 'queued',
    created_at REAL
);
CREATE TABLE IF NOT EXISTS learning_log (        -- журнал циклов обучения
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    trigger     TEXT,
    started_at  REAL,
    finished_at REAL,
    studied     INTEGER DEFAULT 0,
    added       INTEGER DEFAULT 0,
    resolved    INTEGER DEFAULT 0,
    avg_gain    REAL DEFAULT 0,
    details     TEXT
);
CREATE TABLE IF NOT EXISTS model_weights (       -- веса «оценщика уверенности» (учатся на 👍/👎)
    name  TEXT PRIMARY KEY,
    value REAL
);
CREATE TABLE IF NOT EXISTS chats (               -- ветки диалогов в чате
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    title      TEXT,
    mode       TEXT DEFAULT 'chat',              -- chat / code
    created_at REAL,
    updated_at REAL
);
CREATE TABLE IF NOT EXISTS macros (              -- Evolve Code: выученные команды «фраза → действие»
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    phrase     TEXT UNIQUE,
    command    TEXT,
    uses       INTEGER DEFAULT 0,
    created_at REAL
);
CREATE TABLE IF NOT EXISTS code_log (            -- Evolve Code: журнал всех действий на компьютере
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    chat_id    INTEGER,
    action     TEXT,                             -- JSON действия
    status     TEXT,                             -- done / failed / skipped / denied
    output     TEXT,
    created_at REAL
);
"""

CODE_SETTINGS = {
    "code_enabled": "0",          # пользователь подтвердил управление компьютером
    "code_mode": "ask",           # ask = спрашивать каждое действие, auto = опасные всё равно спрашивать
    "code_perms": "",             # через запятую: shell,apps,install,input,files
    "code_workspace": "",         # папка проектов (по умолчанию ~/EvolveProjects)
    "code_consent": "computer",   # computer = нативное окно «Разрешить?» на самом ПК; browser = кнопки в чате
    "code_remote": "0",           # 1 = разрешить команды из чата по сети (всегда с окном согласия на ПК)
}

SEED_QA = [
    ("привет", "Привет! Я {name} — ИИ, который сам учится каждый час. Спроси меня о чём-нибудь."),
    ("здравствуй", "Здравствуй! Чем могу помочь?"),
    ("как дела", "Отлично! Постоянно изучаю что-то новое. А у тебя как?"),
    ("кто ты", "Я {name} — самообучающийся ИИ, написанный с нуля. Знания храню в базе SQLite, "
               "каждый час анализирую свои ответы и изучаю новое в интернете (Википедия)."),
    ("что ты умеешь", "Отвечаю на вопросы по тому, что уже изучил. Если не знаю — запоминаю вопрос "
                      "и изучаю тему в следующем цикле обучения. Ставь 👍/👎 — так я учусь быстрее."),
    ("как тебя зовут", "Меня зовут {name}."),
    ("спасибо", "Пожалуйста! Обращайся."),
    ("пока", "Пока! А я пока ещё поучусь."),
]


def connect():
    os.makedirs(DATA_DIR, exist_ok=True)
    con = sqlite3.connect(DB_PATH, timeout=30, check_same_thread=False)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("PRAGMA busy_timeout=30000")
    return con


def init_db():
    con = connect()
    con.executescript(SCHEMA)
    cols = {r["name"] for r in con.execute("PRAGMA table_info(conversations)")}
    if "chat_id" not in cols:  # миграция старой базы
        con.execute("ALTER TABLE conversations ADD COLUMN chat_id INTEGER")
    tcols = {r["name"] for r in con.execute("PRAGMA table_info(topics)")}
    if "lang" not in tcols:
        con.execute("ALTER TABLE topics ADD COLUMN lang TEXT DEFAULT 'ru'")
    if "prio" not in tcols:
        con.execute("ALTER TABLE topics ADD COLUMN prio INTEGER DEFAULT 5")
    if "user_id" not in {r["name"] for r in con.execute("PRAGMA table_info(chats)")}:
        con.execute("ALTER TABLE chats ADD COLUMN user_id INTEGER")
    if "user_id" not in {r["name"] for r in con.execute("PRAGMA table_info(conversations)")}:
        con.execute("ALTER TABLE conversations ADD COLUMN user_id INTEGER")
    for k, v in {**DEFAULT_SETTINGS, **CODE_SETTINGS}.items():
        con.execute("INSERT OR IGNORE INTO settings(key, value) VALUES(?, ?)", (k, v))
    con.commit()
    seed_curriculum(con)
    if con.execute("SELECT COUNT(*) FROM qa").fetchone()[0] == 0:
        now = time.time()
        con.executemany(
            "INSERT INTO qa(question, answer, source, created_at) VALUES(?, ?, 'seed', ?)",
            [(q, a, now) for q, a in SEED_QA],
        )
    con.commit()
    con.close()


def seed_curriculum(con):
    """Кладёт учебную программу в очередь. При новой версии программы (curriculum.VERSION)
    до-добавляет новые темы на всех базах — старые не дублируются (topic UNIQUE)."""
    from . import curriculum
    ver = str(getattr(curriculum, "VERSION", 1))
    if get_setting(con, "curriculum_version") == ver:
        return
    now = time.time()
    con.executemany("INSERT OR IGNORE INTO topics(topic, lang, prio, created_at) VALUES(?, 'ru', 0, ?)",
                    [(t, now) for t in curriculum.TOPICS])
    con.executemany("INSERT OR IGNORE INTO topics(topic, lang, prio, created_at) VALUES(?, 'en', 1, ?)",
                    [(t, now) for t in curriculum.TOPICS_EN])
    con.executemany("INSERT OR IGNORE INTO words(word, lang, created_at) VALUES(?, 'ru', ?)",
                    [(w, now) for w in curriculum.WORDS])
    set_setting(con, "curriculum_version", ver)
    set_setting(con, "curriculum_seeded", "1")
    con.commit()


def get_setting(con, key):
    row = con.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
    return row["value"] if row else DEFAULT_SETTINGS.get(key)


def get_settings(con):
    data = dict(DEFAULT_SETTINGS)
    data.update({r["key"]: r["value"] for r in con.execute("SELECT key, value FROM settings")})
    return data


def set_setting(con, key, value):
    con.execute(
        "INSERT INTO settings(key, value) VALUES(?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (key, str(value)),
    )
    con.commit()


def bump_version(con):
    """Сообщает всем процессам (чат .exe, сервер), что знания изменились."""
    v = int(get_setting(con, "knowledge_version") or 0) + 1
    set_setting(con, "knowledge_version", v)
    return v

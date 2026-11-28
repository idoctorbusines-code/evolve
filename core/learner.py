"""Цикл самообучения (по умолчанию каждый час).

1. САМОАНАЛИЗ: находит свои слабые ответы — низкая уверенность, оценка 👎,
   вопросы «не знаю», а также темы, которые ему задали на обучающей площадке.
2. ИНТЕРНЕТ: по каждой слабой теме ищет статьи в Википедии, режет их на
   фрагменты и сохраняет в SQLite.
3. ПЕРЕПРОВЕРКА: заново отвечает на эти же вопросы и сравнивает уверенность
   «до» и «после». Решённые вопросы закрываются, результат пишется в журнал.
4. Если слабых мест нет — изучает случайные статьи (любопытство).
"""
import json
import re
import threading
import time

from . import db, web
from .text import clean, keywords, sentences

_cycle_lock = threading.Lock()


def chunk_article(text, size=500):
    """Режет статью на фрагменты по 2-5 предложений, выкидывая заголовки и мусор."""
    chunks = []
    for para in clean(text).split("\n"):
        para = para.strip()
        if len(para) < 60 or re.match(r"^=+.*=+$", para):
            continue
        buf = ""
        for s in sentences(para):
            if len(buf) + len(s) > size and buf:
                chunks.append(buf.strip())
                buf = ""
            buf += s + " "
        if len(buf.strip()) >= 60:
            chunks.append(buf.strip())
    return chunks[:60]


def ingest_title(con, title, lang, trust=1.0):
    """trust: первый результат поиска надёжнее (1.0), следующие — меньше."""
    if con.execute("SELECT 1 FROM knowledge WHERE title=? LIMIT 1", (title,)).fetchone():
        return 0
    art = web.article(title, lang)
    if not art or not art["text"]:
        return 0
    if con.execute("SELECT 1 FROM knowledge WHERE title=? LIMIT 1", (art["title"],)).fetchone():
        return 0
    now = time.time()
    rows = [("wikipedia", art["title"], c, art["url"], trust, now) for c in chunk_article(art["text"])]
    con.executemany("INSERT INTO knowledge(source, title, text, url, trust, created_at) VALUES(?,?,?,?,?,?)", rows)
    con.commit()
    return len(rows)


def study(con, query, lang, log):
    """Ищет тему в Википедии и сохраняет найденное.
    Возвращает число новых фрагментов или None, если интернет недоступен."""
    kw = " ".join(keywords(query)[:8]) or query
    titles = []
    try:
        titles = web.search(kw, lang)
        if not titles and lang != "en" and kw.isascii():
            lang = "en"
            titles = web.search(kw, lang)
    except Exception as e:  # нет интернета и т.п.
        log.append(f"⚠ ошибка интернета при поиске «{kw}»: {e}")
        return None
    added, failed = 0, 0
    for rank, t in enumerate(titles):
        try:
            n = ingest_title(con, t, lang, trust=1.0 if rank == 0 else 0.7)
        except Exception as e:
            log.append(f"⚠ не удалось скачать «{t}»: {e}")
            failed += 1
            continue
        if n:
            log.append(f"📥 «{t}»: +{n} фрагм.")
        added += n
    if not titles:
        log.append(f"🔍 по «{kw}» ничего не найдено")
    if titles and failed == len(titles):
        return None
    return added


def run_cycle(brain, trigger="auto"):
    if not _cycle_lock.acquire(blocking=False):
        return {"ok": False, "error": "Цикл обучения уже идёт"}
    try:
        return _run(brain, trigger)
    finally:
        _cycle_lock.release()


def _run(brain, trigger):
    con = db.connect()
    s = db.get_settings(con)
    lang = s.get("wiki_lang", "ru")
    limit = int(s.get("topics_per_cycle", 5))
    min_conf = float(s.get("min_confidence", 0.35))
    started = time.time()
    log = []
    cur = con.execute("INSERT INTO learning_log(trigger, started_at, details) VALUES(?, ?, '[]')",
                      (trigger, started))
    log_id = cur.lastrowid
    con.commit()

    # 1. САМОАНАЛИЗ
    todo = []  # (тип, id, текст)
    for r in con.execute("SELECT id, topic FROM topics WHERE status='queued' ORDER BY id LIMIT ?", (limit,)):
        todo.append(("topic", r["id"], r["topic"]))
    for r in con.execute("SELECT id, question FROM unknown WHERE resolved=0 AND attempts<3 "
                         "ORDER BY times DESC, id DESC LIMIT ?", (limit,)):
        todo.append(("unknown", r["id"], r["question"]))
    weak = con.execute(
        "SELECT id, question FROM conversations WHERE reviewed=0 AND channel!='code' AND (confidence<? OR rating=-1) "
        "ORDER BY id DESC LIMIT ?", (min_conf + 0.15, limit)).fetchall()
    seen = {t[2].lower() for t in todo}
    for r in weak:
        if r["question"].lower() not in seen:
            todo.append(("weak", r["id"], r["question"]))
            seen.add(r["question"].lower())
    todo = todo[: limit * 2]
    log.append(f"🧠 самоанализ: найдено {len(todo)} слабых мест")

    internet = s.get("internet_enabled", "1") == "1"
    before = {t[2]: brain.think(t[2])["confidence"] for t in todo if t[0] != "topic"}
    added_total = 0

    # 2. ИНТЕРНЕТ
    if not internet:
        log.append("🌐 интернет выключен в настройках — только самоанализ")
    else:
        for kind, rid, text in todo:
            n = study(con, text, lang, log)
            if n is None:  # сеть недоступна — попытка не засчитывается, попробуем в следующий раз
                continue
            added_total += n
            if kind == "topic":
                con.execute("UPDATE topics SET status=?, added=? WHERE id=?",
                            ("done" if n else "failed", n, rid))
            elif kind == "unknown":
                con.execute("UPDATE unknown SET attempts=attempts+1 WHERE id=?", (rid,))
            con.commit()
        if not todo and s.get("explore_random", "1") == "1":
            try:
                for t in web.random_titles(lang, 2):
                    n = ingest_title(con, t, lang, trust=0.8)
                    added_total += n
                    if n:
                        log.append(f"🎲 любопытство: «{t}» +{n} фрагм.")
            except Exception as e:
                log.append(f"⚠ ошибка интернета: {e}")

    if added_total:
        db.bump_version(con)
    brain.reload()

    # 3. ПЕРЕПРОВЕРКА
    gains, resolved = [], 0
    for q, conf0 in before.items():
        conf1 = brain.think(q)["confidence"]
        gains.append(conf1 - conf0)
        if conf1 >= min_conf:
            con.execute("UPDATE unknown SET resolved=1 WHERE question=?", (q,))
            resolved += 1
        log.append(f"{'✅' if conf1 >= min_conf else '❌'} «{q[:60]}»: {conf0:.2f} → {conf1:.2f}")
    con.execute("UPDATE conversations SET reviewed=1 WHERE reviewed=0")
    avg_gain = sum(gains) / len(gains) if gains else 0.0
    log.append(f"🏁 готово: +{added_total} фрагментов, решено {resolved}, средний рост уверенности {avg_gain:+.2f}")

    con.execute("UPDATE learning_log SET finished_at=?, studied=?, added=?, resolved=?, avg_gain=?, details=? "
                "WHERE id=?", (time.time(), len(todo), added_total, resolved, avg_gain,
                               json.dumps(log, ensure_ascii=False), log_id))
    db.set_setting(con, "last_learn_at", time.time())
    con.commit()
    con.close()
    return {"ok": True, "studied": len(todo), "added": added_total, "resolved": resolved,
            "avg_gain": avg_gain, "log": log}

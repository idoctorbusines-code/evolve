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

from . import db, moderation, web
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


def dedup(con, rows):
    """Убирает дубли фрагментов: и внутри одной пачки, и те, что УЖЕ есть в базе
    (сравнение по тексту). Чтобы Evolve не хранил один и тот же кусок дважды."""
    out, seen = [], set()
    for r in rows:
        text = (r[2] or "").strip()
        if not text or text in seen:
            continue
        if con.execute("SELECT 1 FROM knowledge WHERE text=? LIMIT 1", (r[2],)).fetchone():
            continue
        seen.add(text)
        out.append(r)
    return out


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
    rows = dedup(con, [("wikipedia", art["title"], c, art["url"], trust, now)
                       for c in chunk_article(art["text"]) if moderation.ok_to_learn(c)])  # фильтр + дедуп
    if not rows:
        return 0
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


def ingest_article(con, art, source, trust=0.9):
    """Сохранить статью из любого источника (с фильтром мата/NSFW)."""
    if not art or not art.get("text"):
        return 0
    if con.execute("SELECT 1 FROM knowledge WHERE title=? LIMIT 1", (art["title"],)).fetchone():
        return 0
    now = time.time()
    rows = dedup(con, [(source, art["title"], c, art["url"], trust, now)
                       for c in chunk_article(art["text"]) if moderation.ok_to_learn(c)])
    if not rows:
        return 0
    con.executemany("INSERT INTO knowledge(source, title, text, url, trust, created_at) VALUES(?,?,?,?,?,?)", rows)
    con.commit()
    return len(rows)


def study_extra(con, query, lang, log):
    """Учиться НЕ только по Википедии: Wikibooks, Wikivoyage, Wikiquote."""
    added = 0
    for project, label in web.EXTRA_PROJECTS:
        art = web.extra_source(query, lang, project)
        if art:
            n = ingest_article(con, art, project, trust=0.85)
            if n:
                log.append(f"📘 {label}: «{art['title']}» +{n} фрагм.")
                added += n
    return added


def study_live(con, query, lang="ru"):
    """БЫСТРЫЙ онлайн-поиск под конкретный вопрос (для модели Evolve Online).
    Берёт прямой ответ из интернета (DuckDuckGo) + ОДНУ статью Википедии — чтобы
    ответить быстро. Полное углублённое изучение делает фоновый цикл обучения."""
    added = 0
    try:
        hit = web.duckduckgo(query, timeout=7)     # быстрый ответ из интернета (с жёстким таймаутом)
        if hit and hit.get("text"):
            added += ingest_article(con, {"title": query.strip()[:80] or "ответ из интернета",
                                          "text": hit["text"], "url": hit.get("url", "")},
                                    "интернет", trust=0.95)
    except Exception:
        pass
    # Глубокое изучение (Википедия и т.д.) НЕ блокирует ответ — ставим тему в фоновую очередь.
    try:
        con.execute("INSERT OR IGNORE INTO topics(topic, lang, prio, created_at) VALUES(?, ?, 2, ?)",
                    (query.strip()[:120], lang, time.time()))
        con.commit()
    except Exception:
        pass
    return added


def study_topic(con, title, lang, log):
    """Изучить статью по известному названию (учебный план/ссылка); если нет — поискать."""
    try:
        n = ingest_title(con, title, lang, trust=1.0)
    except Exception as e:
        log.append(f"⚠ «{title}»: {e}")
        return None
    if n:
        log.append(f"📥 «{title}» ({lang}): +{n} фрагм.")
        return n
    return study(con, title, lang, log)  # прямым названием не нашли — пробуем поиск


def queue_links(con, title, lang, limit=4):
    """Поставить в очередь статьи, на которые ссылается изученная — дерево знаний."""
    try:
        links = web.article_links(title, lang, limit=limit)
    except Exception:
        return
    now = time.time()
    con.executemany("INSERT OR IGNORE INTO topics(topic, lang, prio, created_at) VALUES(?, ?, 3, ?)",
                    [(l, lang, now) for l in links])
    con.commit()


def learn_words(con, log, limit=5):
    """Словарь: берёт слова из очереди и сохраняет значения и переводы из Wiktionary."""
    rows = con.execute("SELECT id, word, lang FROM words WHERE status='queued' ORDER BY id LIMIT ?",
                       (limit,)).fetchall()
    added = 0
    for r in rows:
        try:
            art = web.wiktionary(r["word"], r["lang"])
        except Exception as e:
            log.append(f"⚠ словарь «{r['word']}»: {e}")
            return added  # вероятно нет сети — остановимся, слова останутся в очереди
        if art and art["text"]:
            now = time.time()
            raw = [c for c in (chunk_article(art["text"]) or [art["text"][:500]])
                   if moderation.ok_to_learn(c)]  # словарь тоже чистим
            rows = dedup(con, [("wiktionary", f"{art['title']} (словарь)", c, art["url"], 1.0, now) for c in raw])
            if rows:
                con.executemany(
                    "INSERT INTO knowledge(source, title, text, url, trust, created_at) VALUES(?,?,?,?,?,?)", rows)
            con.execute("UPDATE words SET status='done' WHERE id=?", (r["id"],))
            added += len(rows)
            log.append(f"📖 слово «{r['word']}»: +{len(rows)} фрагм.")
        else:
            con.execute("UPDATE words SET status='notfound' WHERE id=?", (r["id"],))
        con.commit()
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

    # 1. САМОАНАЛИЗ + УЧЕБНЫЙ ПЛАН
    todo = []  # (тип, id, текст, язык)
    # слабые места — в первую очередь
    for r in con.execute("SELECT id, question FROM unknown WHERE resolved=0 AND attempts<3 "
                         "ORDER BY times DESC, id DESC LIMIT ?", (limit,)):
        todo.append(("unknown", r["id"], r["question"], lang))
    weak = con.execute(
        "SELECT id, question FROM conversations WHERE reviewed=0 AND channel!='code' AND (confidence<? OR rating=-1) "
        "ORDER BY id DESC LIMIT ?", (min_conf + 0.15, limit)).fetchall()
    seen = {t[2].lower() for t in todo}
    for r in weak:
        if r["question"].lower() not in seen:
            todo.append(("weak", r["id"], r["question"], lang))
            seen.add(r["question"].lower())
    # темы учебного плана / связанные статьи — заполняют остаток
    for r in con.execute("SELECT id, topic, lang FROM topics WHERE status='queued' "
                         "ORDER BY prio, id LIMIT ?", (limit,)):
        todo.append(("topic", r["id"], r["topic"], r["lang"] or "ru"))
    log.append(f"🧠 самоанализ: слабых мест + тем учебного плана — {len(todo)}")

    internet = s.get("internet_enabled", "1") == "1"
    before = {t[2]: brain.think(t[2])["confidence"] for t in todo if t[0] != "topic"}
    added_total = 0

    # 2. ИНТЕРНЕТ
    if not internet:
        log.append("🌐 интернет выключен в настройках — только самоанализ")
    else:
        for kind, rid, text, tlang in todo:
            if kind == "topic":
                n = study_topic(con, text, tlang, log)
            else:
                n = study(con, text, tlang, log)
            if n is None:  # сеть недоступна — попытка не засчитывается, попробуем в следующий раз
                continue
            added_total += n
            if kind == "topic":
                con.execute("UPDATE topics SET status=?, added=? WHERE id=?",
                            ("done" if n else "failed", n, rid))
                if n:
                    queue_links(con, text, tlang)   # ← расширяем дерево знаний
            elif kind == "unknown":
                con.execute("UPDATE unknown SET attempts=attempts+1 WHERE id=?", (rid,))
            con.commit()
        # 2в. ДОП. ИСТОЧНИКИ (не только Википедия) — по первым темам цикла
        for _, _, text, tlang in todo[:2]:
            added_total += study_extra(con, text, tlang, log)
        # 2б. СЛОВАРЬ — несколько слов за цикл
        added_total += learn_words(con, log, limit=7) or 0
        # запасной вариант: если совсем нечего было учить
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

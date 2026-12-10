"""Мозг Evolve AI, написанный с нуля.

Как он думает:
1. Ищет кандидатов-ответов в своей памяти (SQLite) алгоритмом BM25:
   - пары вопрос→ответ, которым его научили на обучающей площадке;
   - фрагменты знаний, которые он сам скачал из интернета.
2. Для каждого кандидата считает признаки (покрытие вопроса, сила совпадения,
   доверие к источнику, прошлые оценки 👍/👎) и прогоняет их через свою
   маленькую нейросеть-оценщик (логистическая регрессия). Получается «уверенность».
3. Из лучшего фрагмента собирает ответ из самых подходящих предложений.
4. Каждая оценка 👍/👎 — это шаг обучения оценщика (градиентный спуск).
5. Если уверенность низкая — честно говорит «не знаю» и ставит вопрос в очередь:
   в ближайший час он сам найдёт ответ в интернете (см. learner.py).
"""
import json
import math
import re
import threading
import time
from collections import Counter, defaultdict

from . import conversation, db, instant, moderation
from .text import sentences, tokens

FEATURES = ["coverage", "strength", "is_qa", "trust", "feedback", "title", "intro"]
DEFAULT_WEIGHTS = {"coverage": 5.0, "strength": 2.0, "is_qa": 1.5, "trust": 1.5, "feedback": 1.5,
                   "title": 1.0, "intro": 2.0, "bias": -5.3}
DEFINE_RE = re.compile(r"\b(что так(ое|ая|ой)|кто так(ой|ая|ие)|что это|что значит|что означает|"
                       r"what is|what are|who is|who was|определение)\b", re.IGNORECASE)
LEARNING_RATE = 0.3


def sigmoid(x):
    return 1.0 / (1.0 + math.exp(-max(-30.0, min(30.0, x))))


class BM25:
    def __init__(self, docs, k1=1.5, b=0.75):
        self.k1, self.b = k1, b
        self.tfs = [Counter(d) for d in docs]
        self.lens = [len(d) for d in docs]
        self.n = len(docs)
        self.avg = (sum(self.lens) / self.n) if self.n else 1.0
        df = Counter()
        for tf in self.tfs:
            df.update(tf.keys())
        self.idf = {t: math.log(1 + (self.n - c + 0.5) / (c + 0.5)) for t, c in df.items()}
        self.max_idf = math.log(1 + (self.n + 0.5) / 0.5)
        self.inv = defaultdict(list)
        for i, tf in enumerate(self.tfs):
            for t in tf:
                self.inv[t].append(i)

    def weight(self, term):
        return self.idf.get(term, self.max_idf)

    def search(self, query, k=10):
        scores = defaultdict(float)
        for t in set(query):
            idf = self.idf.get(t)
            if not idf:
                continue
            for i in self.inv[t]:
                f = self.tfs[i][t]
                norm = f + self.k1 * (1 - self.b + self.b * self.lens[i] / (self.avg or 1))
                scores[i] += idf * f * (self.k1 + 1) / norm
        return sorted(scores.items(), key=lambda x: -x[1])[:k]

    def score_doc(self, query, i):
        s = 0.0
        for t in set(query):
            f = self.tfs[i].get(t, 0)
            if f:
                norm = f + self.k1 * (1 - self.b + self.b * self.lens[i] / (self.avg or 1))
                s += self.idf[t] * f * (self.k1 + 1) / norm
        return s

    def coverage(self, query, i):
        """Какая доля вопроса (с учётом важности слов) встречается в документе."""
        q = set(query)
        if not q:
            return 0.0
        total = sum(self.weight(t) for t in q)
        hit = sum(self.weight(t) for t in q if t in self.tfs[i])
        return hit / total if total else 0.0

    def doc_coverage(self, query, i):
        """Какая доля документа объяснена вопросом (нужно для коротких Q&A)."""
        terms = set(self.tfs[i])
        if not terms:
            return 0.0
        q = set(query)
        total = sum(self.weight(t) for t in terms)
        hit = sum(self.weight(t) for t in terms if t in q)
        return hit / total if total else 0.0


class Brain:
    def __init__(self):
        db.init_db()
        self.lock = threading.RLock()
        self.version = None
        self.con = db.connect()
        self.reload()

    # ---------- память ----------
    def reload(self):
        import gc
        with self.lock:
            con = self.con
            # Освобождаем старые структуры ДО сборки новых. Иначе на миг в памяти висят
            # и старый, и новый индекс сразу (двойная память) — и на 512 МБ Render сервер
            # падает по нехватке памяти (OOM) и уходит в бесконечный перезапуск.
            self.qa = self.qa_index = self.kn = self.kn_index = self.intro_by_term = None
            gc.collect()
            self.version = db.get_setting(con, "knowledge_version")
            self.settings = db.get_settings(con)
            self.qa = [dict(r) for r in con.execute("SELECT id, question, answer, score FROM qa")]
            self.qa_index = BM25([tokens(r["question"], keep_stop=True) for r in self.qa])
            # ВАЖНО: сам текст фрагментов НЕ держим в памяти (это сотни МБ при десятках тысяч
            # фрагментов). Токенизируем на лету для поискового индекса, а текст достаём из SQLite
            # по id только в момент, когда реально собираем ответ (см. _compose).
            self.kn = []
            self.intro_by_term = defaultdict(list)  # слово заголовка → вступления статей
            toks = []
            seen = set()
            for r in con.execute("SELECT id, title, text, trust, score FROM knowledge ORDER BY id"):
                title = r["title"] or ""
                i = len(self.kn)
                intro = 0.0 if title in seen else 1.0   # первый фрагмент статьи = определение
                title_tokens = set(tokens(title))
                self.kn.append({"id": r["id"], "title": r["title"], "trust": r["trust"],
                                "score": r["score"], "intro": intro, "title_tokens": title_tokens})
                toks.append(tokens(title + " " + (r["text"] or "")))
                if intro:
                    for t in title_tokens:
                        self.intro_by_term[t].append(i)
                seen.add(title)
            self.kn_index = BM25(toks)
            del toks
            gc.collect()
            w = dict(DEFAULT_WEIGHTS)
            w.update({r["name"]: r["value"] for r in con.execute("SELECT name, value FROM model_weights")})
            self.weights = w

    def _maybe_reload(self):
        v = db.get_setting(self.con, "knowledge_version")
        if v != self.version:
            self.reload()

    def stats(self):
        return {"qa": len(self.qa), "knowledge": len(self.kn), "weights": self.weights}

    # ---------- мышление ----------
    def _score(self, f):
        w = self.weights
        return sigmoid(w["bias"] + sum(w[name] * f[name] for name in FEATURES))

    def _candidates(self, question):
        q_all = tokens(question, keep_stop=True)
        q_key = tokens(question) or q_all
        cands = []
        for i, s in self.qa_index.search(q_all, k=5):
            r = self.qa[i]
            cov = self.qa_index.coverage(q_all, i) * self.qa_index.doc_coverage(q_all, i)
            f = {"coverage": cov, "strength": s / (s + 8), "is_qa": 1.0, "trust": 1.0,
                 "feedback": math.tanh((r["score"] or 0) / 3), "title": 0.0, "intro": 0.0}
            cands.append({"kind": "qa", "i": i, "f": f})
        q_set = set(q_key)
        q_w = sum(self.kn_index.weight(t) for t in q_set) or 1.0
        define = 1.0 if DEFINE_RE.search(question) else 0.4  # вопрос «что такое / кто такой»
        hits = dict(self.kn_index.search(q_key, k=30))
        for t in q_set:  # вступления статей с подходящим заголовком — всегда в кандидатах
            for i in self.intro_by_term.get(t, [])[:20]:
                if i not in hits:
                    hits[i] = self.kn_index.score_doc(q_key, i)
        for i, s in hits.items():
            r = self.kn[i]
            tt = r["title_tokens"]
            title_cov = sum(self.kn_index.weight(t) for t in q_set & tt) / q_w
            t_w = sum(self.kn_index.weight(t) for t in tt) or 1.0
            title_prec = sum(self.kn_index.weight(t) for t in q_set & tt) / t_w  # насколько точно совпал заголовок
            title = title_cov * (0.5 + 0.5 * title_prec)
            f = {"coverage": self.kn_index.coverage(q_key, i), "strength": s / (s + 8), "is_qa": 0.0,
                 "trust": r["trust"] if r["trust"] is not None else 1.0,
                 "feedback": math.tanh((r["score"] or 0) / 3),
                 "title": title, "intro": r["intro"] * title * define}
            cands.append({"kind": "knowledge", "i": i, "f": f})
        for c in cands:
            c["conf"] = self._score(c["f"])
        cands.sort(key=lambda c: -c["conf"])
        return cands, q_key

    def _compose(self, idx, q_key, max_sent=3, max_chars=700):
        """Собирает ответ из самых подходящих предложений фрагмента."""
        doc = self.kn[idx]
        # текст фрагмента не держим в памяти — достаём из базы по id только сейчас, когда нужен
        row = self.con.execute("SELECT text FROM knowledge WHERE id=?", (doc["id"],)).fetchone()
        sents = sentences((row["text"] if row else "") or "")
        q = set(q_key)
        scored = []
        for n, s in enumerate(sents):
            st = set(tokens(s))
            score = sum(self.kn_index.weight(t) for t in q & st)
            scored.append((score, n, s))
        best = sorted(scored, key=lambda x: (-x[0], x[1]))[:max_sent]
        if not best or best[0][0] == 0:
            chosen = sents[:2]
        else:
            keep = sorted(n for sc, n, _ in best if sc > 0)  # порядок как в исходном тексте
            chosen = [sents[n] for n in keep]
        out, total = [], 0
        for s in chosen:
            if total + len(s) > max_chars and out:
                break
            out.append(s)
            total += len(s)
        return " ".join(out)

    def deep_answer(self, question, model="max"):
        """Max/Apex/Astra: собирают развёрнутый ответ из НЕСКОЛЬКИХ источников."""
        with self.lock:
            self._maybe_reload()
            cands, q_key = self._candidates(question)
            top_n = {"astra": 4, "apex": 3}.get(model, 2)
            max_sent = {"astra": 8, "apex": 6}.get(model, 4)
            max_chars = {"astra": 1800, "apex": 1300}.get(model, 850)
            min_c = 0.3 if model == "astra" else 0.4   # Astra смелее берёт источники
            kn = [c for c in cands if c["kind"] == "knowledge" and c["conf"] >= min_c][:top_n]
            parts, srcs = [], []
            for c in kn:
                comp = self._compose(c["i"], q_key, max_sent=max_sent, max_chars=max_chars)
                title = self.kn[c["i"]]["title"]
                if comp and title not in srcs:
                    parts.append(comp)
                    srcs.append(title)
            if len(parts) < 1:
                return None
            tag = {"astra": "Astra", "apex": "Apex"}.get(model, "Max")
            icon = {"astra": "🌌", "apex": "🔮"}.get(model, "🔮")
            body = "\n\n".join(parts)
            return f"{icon} Evolve {tag} — развёрнутый ответ из {len(parts)} источн.:\n\n{body}\n\n📚 Источники: " + " · ".join(srcs)

    def simpler(self, question):
        """«Объясни проще»: один-два самых важных предложения из лучшего источника."""
        with self.lock:
            self._maybe_reload()
            cands, q_key = self._candidates(question)
            kn = [c for c in cands if c["kind"] == "knowledge" and c["conf"] >= 0.3]
            if kn:
                s = self._compose(kn[0]["i"], q_key, max_sent=1, max_chars=280)
                if s:
                    return s
            if cands and cands[0]["kind"] == "qa":
                return self.qa[cands[0]["i"]]["answer"].replace("{name}", self.settings.get("bot_name", "Evolve"))
            return None

    def related(self, question, n=3):
        """Подсказать похожие вопросы по заголовкам найденных знаний."""
        with self.lock:
            self._maybe_reload()
            cands, _ = self._candidates(question)
            out, seen = [], set()
            for c in cands:
                if c["kind"] != "knowledge" or c["conf"] < 0.2:
                    continue
                base = self.kn[c["i"]]["title"].split("(")[0].strip()
                low = base.lower()
                if len(base) < 3 or low in seen or low in question.lower():
                    continue
                seen.add(low)
                out.append(f"Что такое {base}?")
                if len(out) >= n:
                    break
            return out

    def search_titles(self, query, limit=14):
        """Поиск по базе знаний: какие темы Evolve уже знает (список заголовков)."""
        with self.lock:
            self._maybe_reload()
            query = (query or "").strip()
            if not query:
                titles, seen = [], set()
                for r in reversed(self.kn):
                    if r["title"] not in seen:
                        seen.add(r["title"])
                        titles.append(r["title"])
                    if len(titles) >= limit:
                        break
                return titles
            out, seen = [], set()
            for i, _ in self.kn_index.search(tokens(query), k=80):
                t = self.kn[i]["title"]
                if t not in seen:
                    seen.add(t)
                    out.append(t)
                if len(out) >= limit:
                    break
            if len(out) < limit:          # запас: поиск по подстроке заголовка (напр. «солн» → «Солнце»)
                low = query.lower()
                for r in self.kn:
                    t = r["title"]
                    if t not in seen and low in (t or "").lower():
                        seen.add(t)
                        out.append(t)
                        if len(out) >= limit:
                            break
            return out

    def think(self, question):
        """Ответ без записи в журнал (нужен для самопроверки)."""
        with self.lock:
            self._maybe_reload()
            cands, q_key = self._candidates(question)
            name = self.settings.get("bot_name", "Evolve")
            min_conf = float(self.settings.get("min_confidence", 0.35))
            if not cands:
                return {"answer": None, "confidence": 0.0, "kind": "unknown", "ref_id": None,
                        "features": None, "source": None, "min_conf": min_conf}
            best = cands[0]
            if best["kind"] == "qa":
                r = self.qa[best["i"]]
                text, ref, source = r["answer"].replace("{name}", name), r["id"], "обучение"
            else:
                r = self.kn[best["i"]]
                text, ref, source = self._compose(best["i"], q_key), r["id"], r["title"]
            return {"answer": text, "confidence": best["conf"], "kind": best["kind"], "ref_id": ref,
                    "features": best["f"], "source": source, "min_conf": min_conf}

    def answer(self, question, channel="chat", chat_id=None, user_id=None, model="evolve1", mode="friendly"):
        question = (question or "").strip()
        if not question:
            return {"id": None, "answer": "Напиши вопрос 🙂", "confidence": 0, "source": None}
        if moderation.is_nsfw(question):   # модерация: не отвечаем на явные NSFW-запросы
            return {"id": None, "answer": "Извини, на такие темы я не отвечаю. Спроси что-нибудь другое 🙂",
                    "confidence": 1.0, "source": None, "known": True}
        name = self.settings.get("bot_name", "Evolve")
        conv = conversation.reply(question, mode, name)  # естественное общение
        if conv:
            return self._store(question, conv, 1.0, "chat", None, None, channel, chat_id, user_id, None,
                               reasoning="Это обычное общение (приветствие/разговор) — ответил сам, без поиска по знаниям.")
        fast = instant.answer(question)  # калькулятор / время / система — точный мгновенный ответ
        if fast:
            text, src = fast
            return self._store(question, text, 1.0, "instant", None, None, channel, chat_id, user_id, src,
                               reasoning=f"Посчитал/определил сам ({src}), без интернета — это точный мгновенный ответ.")
        res = self.think(question)
        conf, min_conf = res["confidence"], res["min_conf"]
        if model in ("max", "apex", "astra"):     # продвинутые модели отвечают смелее
            lower = 0.15 if model == "astra" else 0.1
            min_conf = max(0.15 if model == "astra" else 0.2, min_conf - lower)
        if res["answer"] is None or conf < min_conf:
            kind = "unknown"
            if (res["answer"] and res["kind"] == "knowledge" and conf >= min_conf * 0.6
                    and res["features"]["coverage"] >= 0.75):
                text = ("Я пока не уверен, но, возможно, это поможет:\n" + res["answer"] +
                        "\n\n(Я запомнил вопрос и изучу тему в ближайшем цикле обучения.)")
            else:
                text = ("Пока не знаю ответа 🤔 Я запомнил вопрос — в ближайший час изучу эту тему "
                        "в интернете. Или научи меня на обучающей площадке.")
            self._remember_unknown(question)
        else:
            kind, text = res["kind"], res["answer"]
            if res["kind"] == "knowledge":
                deep = self.deep_answer(question, model) if model in ("max", "apex", "astra") else None
                text = deep if deep else text + f"\n\n📚 Источник: {res['source']}"
        text = moderation.censor(text)  # модерация: цензурируем мат на всякий случай
        feat = res.get("features") or {}
        cov = int((feat.get("coverage") or 0) * 100)
        if kind == "unknown":
            reasoning = ("Выделил ключевые слова вопроса и поискал в своей памяти. Подходящего фрагмента "
                         "с достаточной уверенностью не нашёл — поэтому честно говорю «не знаю» и ставлю "
                         "вопрос в очередь на изучение.")
        else:
            reasoning = (f"Выделил ключевые слова и просмотрел {len(self.kn)} фрагментов знаний. "
                         f"Лучший источник — «{res['source']}»: покрывает вопрос на {cov}%, "
                         f"уверенность {int(conf * 100)}%. Собрал ответ из его самых подходящих предложений.")
        return self._store(question, text, conf, res["kind"], res["ref_id"], res["features"],
                           channel, chat_id, user_id, res["source"], known=kind != "unknown", reasoning=reasoning)

    def _store(self, question, text, conf, kind, ref_id, features, channel, chat_id, user_id, source,
               known=True, reasoning=None):
        with self.lock:
            cur = self.con.execute(
                "INSERT INTO conversations(question, answer, confidence, kind, ref_id, features, channel, chat_id,"
                " user_id, reviewed, created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                (question, text, conf, kind, ref_id, json.dumps(features) if features else None,
                 channel, chat_id, user_id, 1 if kind in ("chat", "instant") else 0, time.time()))
            if kind == "knowledge" and ref_id:
                self.con.execute("UPDATE knowledge SET uses=uses+1 WHERE id=?", (ref_id,))
            self.con.commit()
        return {"id": cur.lastrowid, "answer": text, "confidence": round(conf, 3), "source": source,
                "known": known, "reasoning": reasoning}

    def _remember_unknown(self, question):
        with self.lock:
            self.con.execute(
                "INSERT INTO unknown(question, created_at) VALUES(?, ?) "
                "ON CONFLICT(question) DO UPDATE SET times=times+1, resolved=0",
                (question, time.time()),
            )
            self.con.commit()

    # ---------- обучение ----------
    def feedback(self, conv_id, rating):
        """👍 = 1, 👎 = -1. Обучает оценщика и меняет репутацию источника."""
        rating = 1 if int(rating) > 0 else -1
        with self.lock:
            row = self.con.execute("SELECT * FROM conversations WHERE id=?", (conv_id,)).fetchone()
            if not row:
                return False
            self.con.execute("UPDATE conversations SET rating=? WHERE id=?", (rating, conv_id))
            table = {"qa": "qa", "knowledge": "knowledge"}.get(row["kind"])
            if table and row["ref_id"]:
                self.con.execute(f"UPDATE {table} SET score=score+? WHERE id=?", (rating, row["ref_id"]))
            was_unknown = (row["confidence"] or 0) < float(self.settings.get("min_confidence", 0.35))
            # 👍 за честное «не знаю» не должно учить оценщик, что слабый кандидат — хороший
            if row["features"] and not (was_unknown and rating > 0):
                f = json.loads(row["features"])
                y = 1.0 if rating > 0 else 0.0
                p = self._score(f)
                grad = p - y
                self.weights["bias"] -= LEARNING_RATE * grad
                for name in FEATURES:
                    self.weights[name] -= LEARNING_RATE * grad * f.get(name, 0.0)
                self.con.executemany(
                    "INSERT INTO model_weights(name, value) VALUES(?, ?) "
                    "ON CONFLICT(name) DO UPDATE SET value=excluded.value",
                    list(self.weights.items()),
                )
            if rating < 0:  # плохой ответ — вопрос уходит на переизучение
                self.con.execute(
                    "INSERT INTO unknown(question, created_at) VALUES(?, ?) "
                    "ON CONFLICT(question) DO UPDATE SET times=times+1, resolved=0",
                    (row["question"], time.time()),
                )
            self.con.commit()
            db.bump_version(self.con)
        return True

    def teach(self, question, answer):
        question, answer = (question or "").strip(), (answer or "").strip()
        if not question or not answer:
            return False
        with self.lock:
            self.con.execute("INSERT INTO qa(question, answer, source, created_at) VALUES(?, ?, 'user', ?)",
                             (question, answer, time.time()))
            self.con.execute("UPDATE unknown SET resolved=1 WHERE question=?", (question,))
            self.con.commit()
            db.bump_version(self.con)
        return True

    def reset_weights(self):
        with self.lock:
            self.con.execute("DELETE FROM model_weights")
            self.con.commit()
            db.bump_version(self.con)

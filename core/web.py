"""Доступ в интернет: Википедия и Wiktionary через официальный API (без ключей)."""
import json
import re
import time
import urllib.error
import urllib.parse
import urllib.request

UA = "EvolveAI/1.0 (local self-learning assistant; python-urllib)"


_last_call = [0.0]
MIN_GAP = 1.5  # секунд между запросами — вежливо к Википедии


def _get(lang, params, timeout=20, retries=3, project="wikipedia"):
    params = dict(params, format="json", formatversion="2", maxlag="5")
    url = f"https://{lang}.{project}.org/w/api.php?" + urllib.parse.urlencode(params)
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept-Encoding": "identity"})
    for attempt in range(retries + 1):
        wait = _last_call[0] + MIN_GAP - time.time()
        if wait > 0:
            time.sleep(wait)
        _last_call[0] = time.time()
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return json.loads(r.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            if e.code in (429, 503) and attempt < retries:
                retry_after = e.headers.get("Retry-After")
                time.sleep(min(60, int(retry_after)) if retry_after and retry_after.isdigit() else 5 * (attempt + 1))
                continue
            raise


def search(query, lang="ru", limit=2, project="wikipedia"):
    data = _get(lang, {"action": "query", "list": "search", "srsearch": query, "srlimit": limit},
                project=project)
    return [h["title"] for h in data.get("query", {}).get("search", [])]


def article(title, lang="ru", max_chars=15000, project="wikipedia"):
    data = _get(lang, {"action": "query", "prop": "extracts", "explaintext": 1,
                       "redirects": 1, "titles": title}, project=project)
    pages = data.get("query", {}).get("pages", [])
    if not pages or "extract" not in pages[0]:
        return None
    p = pages[0]
    url = f"https://{lang}.{project}.org/wiki/" + urllib.parse.quote(p["title"].replace(" ", "_"))
    return {"title": p["title"], "text": (p.get("extract") or "")[:max_chars], "url": url}


# Дополнительные бесплатные источники Викимедиа (кроме Википедии).
EXTRA_PROJECTS = [("wikibooks", "учебник"), ("wikivoyage", "путеводитель"), ("wikiquote", "цитаты")]


def extra_source(query, lang="ru", project="wikibooks"):
    """Найти и взять статью из другого проекта Викимедиа по запросу."""
    try:
        titles = search(query, lang, 1, project=project)
        if not titles:
            return None
        return article(titles[0], lang, project=project)
    except Exception:
        return None


def random_titles(lang="ru", n=2):
    data = _get(lang, {"action": "query", "list": "random", "rnnamespace": 0, "rnlimit": n})
    return [r["title"] for r in data.get("query", {}).get("random", [])]


_SKIP_LINK = re.compile(r"^(Список|Категория|Шаблон|List of|Category|Template|\d)", re.IGNORECASE)


def article_links(title, lang="ru", limit=8):
    """Названия статей, на которые ссылается данная — чтобы учиться дальше по дереву знаний."""
    data = _get(lang, {"action": "query", "prop": "links", "titles": title,
                       "plnamespace": 0, "pllimit": 60, "redirects": 1})
    pages = data.get("query", {}).get("pages", [])
    if not pages:
        return []
    out = []
    for link in pages[0].get("links", []):
        t = link.get("title", "")
        if ":" in t or _SKIP_LINK.match(t) or len(t) < 3:
            continue
        if lang != "en" and t.isascii():  # для русской вики — пропускаем иностранные ссылки/сноски
            continue
        out.append(t)
    return out[:limit]


def duckduckgo(query, timeout=12):
    """Прямой ответ из интернета через DuckDuckGo Instant Answer API (бесплатно, без ключей).

    Возвращает краткий текстовый ответ (определение/факт) или None. Это НЕ Википедия —
    отдельный поиск по интернету, чтобы Evolve Online отвечал реально «из сети»."""
    url = "https://api.duckduckgo.com/?" + urllib.parse.urlencode(
        {"q": query, "format": "json", "no_html": "1", "skip_disambig": "1", "t": "evolve"})
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept-Encoding": "identity"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            data = json.loads(r.read().decode("utf-8"))
    except Exception:
        return None
    for key in ("AbstractText", "Answer", "Definition"):
        v = data.get(key)
        if isinstance(v, str) and len(v.strip()) > 20:
            src = data.get("AbstractSource") or "DuckDuckGo"
            return {"text": v.strip(), "source": src,
                    "url": data.get("AbstractURL") or "https://duckduckgo.com"}
    for t in (data.get("RelatedTopics") or []):   # запасной вариант — связанные темы
        if isinstance(t, dict) and isinstance(t.get("Text"), str) and len(t["Text"]) > 20:
            return {"text": t["Text"].strip(), "source": "DuckDuckGo",
                    "url": t.get("FirstURL") or "https://duckduckgo.com"}
    return None


def wiktionary(word, lang="ru", max_chars=6000):
    """Словарная статья (значения и переводы) из Wiktionary. None, если слова нет."""
    data = _get(lang, {"action": "query", "prop": "extracts", "explaintext": 1,
                       "redirects": 1, "titles": word}, project="wiktionary")
    pages = data.get("query", {}).get("pages", [])
    if not pages or "extract" not in pages[0] or not pages[0].get("extract"):
        return None
    p = pages[0]
    url = f"https://{lang}.wiktionary.org/wiki/" + urllib.parse.quote(p["title"].replace(" ", "_"))
    return {"title": p["title"], "text": p["extract"][:max_chars], "url": url}

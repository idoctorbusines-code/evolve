"""Доступ в интернет: Википедия через официальный API (без ключей)."""
import json
import time
import urllib.error
import urllib.parse
import urllib.request

UA = "EvolveAI/1.0 (local self-learning assistant; python-urllib)"


_last_call = [0.0]
MIN_GAP = 1.5  # секунд между запросами — вежливо к Википедии


def _get(lang, params, timeout=20, retries=3):
    params = dict(params, format="json", formatversion="2", maxlag="5")
    url = f"https://{lang}.wikipedia.org/w/api.php?" + urllib.parse.urlencode(params)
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


def search(query, lang="ru", limit=2):
    data = _get(lang, {"action": "query", "list": "search", "srsearch": query, "srlimit": limit})
    return [h["title"] for h in data.get("query", {}).get("search", [])]


def article(title, lang="ru", max_chars=15000):
    data = _get(lang, {"action": "query", "prop": "extracts", "explaintext": 1,
                       "redirects": 1, "titles": title})
    pages = data.get("query", {}).get("pages", [])
    if not pages or "extract" not in pages[0]:
        return None
    p = pages[0]
    url = f"https://{lang}.wikipedia.org/wiki/" + urllib.parse.quote(p["title"].replace(" ", "_"))
    return {"title": p["title"], "text": (p.get("extract") or "")[:max_chars], "url": url}


def random_titles(lang="ru", n=2):
    data = _get(lang, {"action": "query", "list": "random", "rnnamespace": 0, "rnlimit": n})
    return [r["title"] for r in data.get("query", {}).get("random", [])]

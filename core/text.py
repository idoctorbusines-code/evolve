"""Обработка текста с нуля: токены, простой стемминг (рус/англ), предложения."""
import re

WORD_RE = re.compile(r"[a-zа-я0-9]+", re.IGNORECASE)
SENT_RE = re.compile(r"(?<=[.!?…])\s+(?=[A-ZА-Я0-9«\"(])")

STOP = set("""
и в во не что он на я с со как а то все она так его но да ты к у же вы за бы по только ее её мне было
вот от меня еще ещё нет о из ему теперь когда даже ну вдруг ли если уже или ни быть был него до вас нибудь
опять уж вам ведь там потом себя ничего ей может они тут где есть надо ней для мы тебя их чем была сам
чтоб без будто чего раз тоже себе под будет ж тогда кто этот того потому этого какой совсем ним здесь этом
один почти мой тем чтобы нее неё сейчас были куда зачем всех никогда можно при наконец два об другой хоть
после над больше тот через эти нас про всего них какая много разве три эту моя впрочем хорошо свою этой
перед иногда лучше чуть том нельзя такой им более всегда конечно всю между это такое расскажи скажи
пожалуйста какие каков какова каково такое такая такой такие является являются означает значит
the a an of to in is are was were be been and or for on at by with from that this it as what who
which how why when where do does did can could please tell me about
""".split())

RU_SUFFIXES = sorted("""
иями ями ами иях ость ости остью ения ение ению ением ании ание анию анием
ого его ому ему ыми ими ией ой ей ий ый ая яя ое ее ые ие ую юю ам ям ах ях ом ем ов ев ью
ться тся ешь ишь ете ите ают яют ует ть ла ли ло ет ит ут ют ат ят ал ил ел
а я ы и у ю е о ь й
""".split(), key=len, reverse=True)
EN_SUFFIXES = ["ations", "ation", "ingly", "ness", "ment", "ing", "ies", "ied", "ed", "es", "ly", "s"]


def clean(s):
    """Убирает знаки ударения из Википедии (дыра́ → дыра)."""
    return (s or "").replace("́", "").replace("̀", "")


def normalize(s):
    return clean(s).lower().replace("ё", "е")


def stem(word):
    w = word
    if len(w) <= 3 or w.isdigit():
        return w
    suffixes = EN_SUFFIXES if w.isascii() else RU_SUFFIXES
    for suf in suffixes:
        if w.endswith(suf) and len(w) - len(suf) >= 3:
            return w[: -len(suf)]
    return w


def words(s):
    return WORD_RE.findall(normalize(s))


def tokens(s, keep_stop=False):
    """Список стемов. keep_stop=True — не выбрасывать служебные слова."""
    out = []
    for w in words(s):
        if not keep_stop and (w in STOP or len(w) < 2):
            continue
        out.append(stem(w))
    return out


def keywords(s):
    """Значимые слова (без стемминга) — для поиска в интернете."""
    return [w for w in words(s) if w not in STOP and len(w) > 1]


def sentences(text):
    text = re.sub(r"\s+", " ", text or "").strip()
    if not text:
        return []
    return [p.strip() for p in SENT_RE.split(text) if p.strip()]

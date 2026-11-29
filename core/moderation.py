"""Модерация: фильтр мата и NSFW-контента.

- при обучении: не сохраняем фрагменты с матом или явной эротикой;
- при ответе: цензурируем мат звёздочками, а на явные NSFW-запросы вежливо отказываем.
Границы слова (lookbehind) убирают ложные срабатывания: «себя», «хлеб», «мудрый», «благо».
"""
import re

_BAD_ROOTS = [
    r"ху[йеё]\w*", r"пизд\w*", r"бля[дц]\w*", r"[еёe]б[аеёиуюля]\w*", r"ёб\w*", r"еб[нлт]\w*",
    r"муд[аоеия]\w*", r"гандон\w*", r"гондон\w*", r"долбо[её]б\w*", r"сук[аиоуе]\b", r"сучар\w*",
    r"пид[оаеёр]р?\w*", r"залуп\w*", r"дроч\w*", r"манд[аы]\b", r"елд\w*",
    r"говн\w*", r"дерьм\w*", r"жоп\w*", r"срак\w*", r"ссан\w*", r"мраз[ьи]\w*",
    r"fuck\w*", r"shit\w*", r"bitch\w*", r"cunt\w*", r"\bdick\w*", r"pussy\w*", r"asshole\w*",
    r"bastard\w*", r"whore\w*", r"\bslut\w*", r"nigg\w*", r"faggot\w*", r"motherf\w*", r"\bcock\w*",
]
_BAD = re.compile(r"(?<![а-яёa-z])(?:" + "|".join(_BAD_ROOTS) + r")", re.IGNORECASE)

_NSFW = re.compile(
    r"\b(порно|porn|xxx|эроти|анальн|оргазм|минет|совокуплен|половой\s+акт|соитие|"
    r"blowjob|orgasm|masturbat|мастурба|генитал|вагин|эякуля|камасутр|изнасил|rape)\w*",
    re.IGNORECASE)


def has_profanity(text):
    return bool(_BAD.search(text or ""))


def is_nsfw(text):
    return bool(_NSFW.search(text or ""))


def censor(text):
    """Мат → звёздочки (первая буква видна): «х**»."""
    if not text:
        return text
    return _BAD.sub(lambda m: m.group(0)[0] + "*" * (len(m.group(0)) - 1), text)


def ok_to_learn(text):
    """True — фрагмент чистый, можно сохранять в знания."""
    return not has_profanity(text) and not is_nsfw(text)

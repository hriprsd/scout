"""Rank files for a task written in plain words. Matches names, not meaning."""

from __future__ import annotations

import math
import re
from functools import lru_cache
from pathlib import PurePosixPath

from scout.store import Card, CardStore

MAX_MATCHES = 10

# Where a word was found -> how much that says about the file
WEIGHTS = {"file name": 3.0, "class": 3.0, "function": 2.5, "export": 2.5,
           "type": 2.0, "folder": 1.5, "import": 0.7}
PARTIAL = 0.6  # `auth` against `authentication`
TEST_FILE = 0.5  # tests repeat the names of the code they cover

_WORD = re.compile(r"[A-Z]+(?![a-z])|[A-Z]?[a-z]+|[^\W\d_A-Za-z]+|\d+")
_STOP = frozenset("""
a an and are as at be by can do does for from how i in into is it its me my new not of on or our
should so that the their then there this to up us use using want we what when where which with you
add added adding change changes create fix fixing implement improve make need remove support update
""".split())


def words(text: str) -> list[str]:
    """Split `rateLimit`, `rate_limit` and `rate limit` into the same stems."""
    return [_stem(w.lower()) for w in _WORD.findall(text)]


def task_terms(task: str) -> list[str]:
    found = [w.lower() for w in _WORD.findall(task)]
    return list(dict.fromkeys(_stem(w) for w in found if w not in _STOP and len(w) > 1))


@lru_cache(maxsize=50_000)
def _stem(word: str) -> str:
    """Drop common endings, so limit/limits/limiting and query/queries agree."""
    if word.endswith("s") and not word.endswith("ss") and len(word) > 3:
        word = word[:-1]
    for ending in ("ing", "ed"):
        if word.endswith(ending) and len(word) - len(ending) >= 4:
            word = word[:-len(ending)]
            if word[-1] == word[-2] and word[-1] not in "ls":
                word = word[:-1]
            break
    if word.endswith("ie") and len(word) > 4:
        return word[:-1]
    if word.endswith("e") and len(word) > 3:
        return word[:-1]
    if word.endswith("y") and len(word) > 3:
        return word[:-1] + "i"
    return word


def find_files(store: CardStore, task: str) -> list[tuple[Card, list[str]]]:
    """The cards that fit the task best, each with the reasons, best first."""
    terms = task_terms(task)
    if not terms:
        return []
    # Cheap first pass: a partial match shares at least four letters
    cards, total = store.mentioning([t[:4].rstrip("i") if len(t) > 3 else t for t in terms])

    hits = [(card, _match(card, terms)) for card in cards]
    seen_in = {t: sum(t in found for _, found in hits) for t in terms}
    wants_tests = "test" in terms

    ranked = []
    for card, found in hits:
        if not found:
            continue
        # A rare word says more than one that is all over the repo
        score = sum(s * math.log(1 + total / seen_in[t]) for t, (s, _, _) in found.items())
        score *= len(found) / len(terms)
        if not wants_tests and _is_test(card.rel_path):
            score *= TEST_FILE
        reasons = [f"{place} `{name}`" for _, place, name in found.values()]
        ranked.append((-score, card.rel_path, card, list(dict.fromkeys(reasons))))
    ranked.sort(key=lambda r: r[:2])
    return [(card, reasons) for _, _, card, reasons in ranked[:MAX_MATCHES]]


def _match(card: Card, terms: list[str]) -> dict[str, tuple[float, str, str]]:
    """term -> (score, place, name) for the best place each term was found in."""
    path = PurePosixPath(card.rel_path)
    places = [("file name", [path.name]), ("class", card.classes),
              ("function", [f.split("(")[0] for f in card.functions]),
              ("export", card.exports), ("type", card.types),
              ("folder", path.parts[:-1]), ("import", card.imports)]
    found: dict[str, tuple[float, str, str]] = {}
    for place, names in places:
        weight = WEIGHTS[place]
        for name in names:
            tokens = words(name)
            for term in terms:
                if term in tokens:
                    score = weight
                elif len(term) > 3 and any(
                    len(t) > 3 and (t.startswith(term) or term.startswith(t)) for t in tokens
                ):
                    score = weight * PARTIAL
                else:
                    continue
                if score > found.get(term, (0.0,))[0]:
                    found[term] = (score, place, name)
    return found


def _is_test(rel_path: str) -> bool:
    parts = PurePosixPath(rel_path.lower()).parts
    return (bool({"test", "tests", "__tests__", "spec"} & set(parts[:-1]))
            or parts[-1].startswith("test_")
            or bool(re.search(r"[._](test|spec)\.\w+$", parts[-1])))

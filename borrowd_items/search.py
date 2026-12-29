"""Matching the words a user searches for against items worded differently."""

import re
from collections.abc import Iterable
from difflib import get_close_matches

from django.db.models import Q, QuerySet

from .models import Item

# Words that mean the same thing for someone looking to borrow an item. Each
# word is singular and lowercase, and belongs to at most one group; plurals
# are derived from it.
SYNONYM_GROUPS: tuple[frozenset[str], ...] = (
    frozenset({"bike", "bicycle"}),
    frozenset({"motorbike", "motorcycle"}),
    frozenset({"tv", "television", "telly"}),
    frozenset({"bbq", "barbecue", "barbeque", "grill"}),
    frozenset({"vacuum", "hoover"}),
    frozenset({"couch", "sofa"}),
    frozenset({"fridge", "refrigerator"}),
    frozenset({"stove", "cooker"}),
    frozenset({"stroller", "pram", "pushchair", "buggy"}),
    frozenset({"crib", "cot"}),
    frozenset({"flashlight", "torch"}),
    frozenset({"wrench", "spanner"}),
    frozenset({"mower", "lawnmower"}),
    frozenset({"strimmer", "weedwhacker", "weedeater"}),
    frozenset({"tarp", "tarpaulin"}),
    frozenset({"backpack", "rucksack", "knapsack"}),
    frozenset({"suitcase", "luggage"}),
    frozenset({"headphone", "earphone", "earbud"}),
    frozenset({"mic", "microphone"}),
    frozenset({"pc", "computer"}),
    frozenset({"phone", "telephone", "cellphone", "smartphone"}),
    frozenset({"photo", "photograph", "picture"}),
    frozenset({"car", "automobile"}),
)

_SYNONYMS: dict[str, frozenset[str]] = {
    word: group for group in SYNONYM_GROUPS for word in group
}

_IRREGULAR_PLURALS = {
    "knife": "knives",
    "shelf": "shelves",
    "scarf": "scarves",
    "child": "children",
    "man": "men",
    "woman": "women",
    "person": "people",
    "foot": "feet",
    "mouse": "mice",
}
_IRREGULAR_SINGULARS = {
    plural: singular for singular, plural in _IRREGULAR_PLURALS.items()
}

_WORD = re.compile(r"\w+")
# Each word adds conditions to the query, so a pasted paragraph is cut short.
_MAX_WORDS = 10
# Shorter words have too many neighbours to guess which one was meant.
_MIN_CORRECTABLE_LENGTH = 4
_SPELLING_SIMILARITY = 0.8


def _singulars(word: str) -> set[str]:
    """The words `word` could be the plural of."""
    if word in _IRREGULAR_SINGULARS:
        return {_IRREGULAR_SINGULARS[word]}
    if len(word) < 4 or not word.endswith("s") or word.endswith("ss"):
        return set()
    singulars = {word[:-1]}
    if word.endswith("ies"):
        singulars.add(word[:-3] + "y")
    elif word.endswith(("ches", "shes", "sses", "xes", "zes", "oes")):
        singulars.add(word[:-2])
    return singulars


def _plural(word: str) -> str:
    if word in _IRREGULAR_PLURALS:
        return _IRREGULAR_PLURALS[word]
    if re.search(r"[^aeiou]y$", word):
        return word[:-1] + "ies"
    if word.endswith(("s", "x", "z", "ch", "sh")):
        return word + "es"
    return word + "s"


def related_words(word: str) -> set[str]:
    """`word` with its singular and plural forms and its synonyms."""
    base_forms = {word} | _singulars(word)
    for form in tuple(base_forms):
        base_forms |= _SYNONYMS.get(form, frozenset())
    return base_forms | {_plural(form) for form in base_forms}


def _matches(queryset: QuerySet[Item], words: Iterable[str]) -> QuerySet[Item]:
    """Items that mention every word, or one related to it, in their name or
    description.
    """
    for word in words:
        # \W behaves the same in Postgres and in SQLite's Python-backed REGEXP;
        # word-boundary escapes don't. Related words match only as whole words,
        # so "crib" doesn't find "cottage" through its synonym "cot".
        related = rf"(^|\W)({'|'.join(sorted(related_words(word)))})(\W|$)"
        queryset = queryset.filter(
            Q(name__icontains=word)
            | Q(description__icontains=word)
            | Q(name__iregex=related)
            | Q(description__iregex=related)
        )
    return queryset


def _correct_spelling(queryset: QuerySet[Item], words: list[str]) -> list[str]:
    """`words` with each unknown one replaced by the most similar known one.

    Known words are the synonyms and those used by the items in `queryset`, so
    a correction never reveals a word from an item the user can't see.
    """
    known = set(_SYNONYMS)
    for name, description in queryset.values_list("name", "description"):
        known.update(_WORD.findall(f"{name} {description}".lower()))

    corrected = []
    for word in words:
        if len(word) >= _MIN_CORRECTABLE_LENGTH and word not in known:
            # People rarely mistype the first letter, and requiring it keeps
            # different things apart ("cable" and "table").
            candidates = sorted(w for w in known if w[0] == word[0])
            word = next(
                iter(get_close_matches(word, candidates, 1, _SPELLING_SIMILARITY)),
                word,
            )
        corrected.append(word)
    return corrected


def search_items(queryset: QuerySet[Item], term: str) -> QuerySet[Item]:
    """The items in `queryset` matching a search term.

    Every word of the term must match, in any order, directly or through a
    plural or synonym. Only when nothing does are likely typos corrected, so a
    correction never adds unrelated items to a search that worked.
    """
    words = list(dict.fromkeys(_WORD.findall(term.lower())))[:_MAX_WORDS]
    if not words:
        return queryset.filter(Q(name__icontains=term) | Q(description__icontains=term))

    matches = _matches(queryset, words)
    if matches.exists():
        return matches
    corrected = _correct_spelling(queryset, words)
    return matches if corrected == words else _matches(queryset, corrected)

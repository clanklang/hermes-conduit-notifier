"""Matching a spoken or written answer to the choices Hermes offered."""

from __future__ import annotations

import json
import re
import unicodedata
from typing import Any

from .cjk_skip_words import (
    _CJK,
    _CJK_SKIP,
    _CJK_SKIP_LEADS_LONGEST_FIRST,
    _CJK_SKIP_TAILS_LONGEST_FIRST,
)
from .skip_words import _BLANK_WORDS, _LEAVE_WORDS, _SKIP_KNOWN, _SKIP_WORDS, SKIP_MAX_WORDS

RECOMMENDED_LABEL = "(Recommended)"


# Words a spoken answer is read with, as Conduit reads them
# (HermesCallWaiting.pickedChoices): the two move together.
_NEGATIONS = frozenset(
    {"not", "no", "don", "dont", "never", "without", "except", "neither", "nor", "instead"}
)


_NUMBER_WORDS = {
    "one": 1,
    "two": 2,
    "three": 3,
    "four": 4,
    "five": 5,
    "six": 6,
    "seven": 7,
    "eight": 8,
    "nine": 9,
    "ten": 10,
    "first": 1,
    "second": 2,
    "third": 3,
    "fourth": 4,
    "fifth": 5,
    "sixth": 6,
    "seventh": 7,
    "eighth": 8,
    "ninth": 9,
    "tenth": 10,
    "1st": 1,
    "2nd": 2,
    "3rd": 3,
    "4th": 4,
    "5th": 5,
    "6th": 6,
    "7th": 7,
    "8th": 8,
    "9th": 9,
    "10th": 10,
}


# Words that may stand around choice numbers ("option 2, please").
_NUMBER_FILLER = frozenset(
    {
        "the",
        "a",
        "an",
        "and",
        "or",
        "option",
        "options",
        "choice",
        "choices",
        "number",
        "numbers",
        "please",
        "pick",
        "choose",
        "go",
        "with",
        "take",
        "i",
        "ll",
        "d",
        "want",
        "that",
        "this",
        "both",
    }
)


# The words after which "one" is still a number ("option one").
_ONE_LEADS = frozenset(
    {"option", "choice", "number", "and", "or", "with", "take", "pick", "choose"}
)


# A spoken request for Hermes to say more before the user chooses: sent as
# the answer, so Hermes explains and asks again.
ASKS_FIRST_LEAD = "Before I choose:"


# Any question of a batch may be left blank, as its card's Skip leaves it
# (hermes-conduit#3080; before, only a form's): by these words, as Conduit reads them
# (HermesCallWaiting.isSkip), in the app's languages. The two move together.
# What the call says back for one left blank.
SKIPPED_ANSWER = "left blank"


def map_answer(answer: str, choices: list[str], multi_select: bool) -> tuple[str, list[str]]:
    """The value a spoken answer sends for a question with ``choices``, and
    the labels it picked: a choice's number or ordinal ("two", "the second
    one", "1 and 3" for several), its label as written, or "the recommended
    one" pick choices, as the card's tap would. Anything else, and an answer
    that asks Hermes to say more first (``ASKS_FIRST_LEAD``), goes as the
    user's own words. Conduit's own mapping is HermesCallWaiting.answerValue
    (Conduit/Voice/HermesCallWaiting.swift): the two move together."""
    text = " ".join(answer.split())
    if not choices or text.casefold().startswith(ASKS_FIRST_LEAD.rstrip(":").casefold()):
        return text, []
    picked = _picked_choices(text, choices, multi_select)
    if not picked:
        return text, []
    labels = [_without_recommended(choices[index]) for index in picked]
    if multi_select:
        return json.dumps([choices[index] for index in picked], ensure_ascii=False), labels
    return choices[picked[0]], labels


def is_skip(answer: Any) -> bool:
    """Whether a spoken answer leaves its question blank: "skip", "I'll
    pass", "leave it blank", "überspringen", "跳过", in the app's languages,
    with at most words like "this one, please" around it. Never a question
    or a negation. Conduit's own is HermesCallWaiting.isSkip
    (Conduit/Voice/HermesCallWaiting.swift): the two move together."""
    if not isinstance(answer, str):
        return False
    text = unicodedata.normalize("NFC", answer).lower()
    if "?" in text or "？" in text:
        return False
    if _CJK.search(text):
        return _cjk_skip("".join(char for char in text if char.isalnum()))
    words = _words(text)
    if not words or len(words) > SKIP_MAX_WORDS or any(word not in _SKIP_KNOWN for word in words):
        return False
    return any(word in _SKIP_WORDS for word in words) or (
        any(word in _BLANK_WORDS for word in words) and any(word in _LEAVE_WORDS for word in words)
    )


def _cjk_skip(text: str) -> bool:
    # Leads go one at a time, the longest first: "这个问题" before "这个".
    while text:
        if any(text.startswith(word) and _only_cjk_tails(text[len(word) :]) for word in _CJK_SKIP):
            return True
        lead = next((lead for lead in _CJK_SKIP_LEADS_LONGEST_FIRST if text.startswith(lead)), None)
        if lead is None:
            return False
        text = text[len(lead) :]
    return False


def _only_cjk_tails(text: str) -> bool:
    while text:
        tail = next((tail for tail in _CJK_SKIP_TAILS_LONGEST_FIRST if text.startswith(tail)), None)
        if tail is None:
            return False
        text = text[len(tail) :]
    return True


def _without_recommended(choice: str) -> str:
    stripped = choice.strip()
    if stripped.casefold().endswith(RECOMMENDED_LABEL.casefold()):
        return stripped[: -len(RECOMMENDED_LABEL)].strip()
    return stripped


def _words(text: str) -> list[str]:
    return re.findall(r"[^\W_]+", text.lower())


def names_one_choice(text: str, choices: list[str]) -> bool:
    """Whether the whole answer is one choice's label, as written ("Pass").
    Conduit's own is HermesCallWaiting.namesOneChoice: the two move
    together."""
    said = _words(text)
    return (
        bool(said) and [_words(_without_recommended(choice)) for choice in choices].count(said) == 1
    )


def _picked_choices(text: str, choices: list[str], multi_select: bool) -> list[int]:
    said = _words(text)
    if not said:
        return []
    labels = [_words(_without_recommended(choice)) for choice in choices]
    # The whole answer is one choice's label.
    if labels.count(said) == 1:
        return [labels.index(said)]
    # Never past a negation: "not the recommended one".
    if any(word in _NEGATIONS for word in said):
        return []
    if any(word.startswith("recommend") or word == "suggested" for word in said):
        marked = [
            index
            for index, choice in enumerate(choices)
            if choice.strip().lower().endswith(RECOMMENDED_LABEL.lower())
        ]
        if len(marked) == 1:
            return marked
    # Numbers, when the words are only numbers and the words around them;
    # "one" after another word ("the second one") stands for a choice.
    counted = [
        index
        for index, word in enumerate(said)
        if word != "one" or index == 0 or said[index - 1] in _ONE_LEADS
    ]
    numbers = [
        _NUMBER_WORDS.get(said[index]) or (int(said[index]) if said[index].isdecimal() else None)
        for index in counted
    ]
    numbers = [number for number in numbers if number is not None]
    filler = all(
        word in _NUMBER_WORDS or word.isdecimal() or word in _NUMBER_FILLER for word in said
    )
    if filler and numbers:
        seen = list(dict.fromkeys(numbers))
        if not all(1 <= number <= len(choices) for number in seen):
            return []
        if not multi_select and len(seen) != 1:
            return []
        return [number - 1 for number in seen]
    # A label said within a few more words ("staging, please").
    contained = [
        index
        for index, label in enumerate(labels)
        if label
        and len(" ".join(label)) >= 3
        and len(said) <= len(label) + 4
        and _contains(said, label)
    ]
    if len(contained) == 1 or (multi_select and contained):
        return contained
    return []


def _contains(words: list[str], part: list[str]) -> bool:
    return any(
        words[start : start + len(part)] == part for start in range(len(words) - len(part) + 1)
    )

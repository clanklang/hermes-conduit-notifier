"""Match the subject and date in Pulse candidate text."""

from __future__ import annotations

import re

_MONTHS = [
    "january",
    "february",
    "march",
    "april",
    "may",
    "june",
    "july",
    "august",
    "september",
    "october",
    "november",
    "december",
]


_DATE_WORDS = frozenset(
    [
        "monday",
        "tuesday",
        "wednesday",
        "thursday",
        "friday",
        "saturday",
        "sunday",
        "jan",
        "feb",
        "mar",
        "apr",
        "jun",
        "jul",
        "aug",
        "sep",
        "sept",
        "oct",
        "nov",
        "dec",
        *_MONTHS,
    ]
)


# Short weekdays, counted only capitalised ("Fri 6 November", not "sat").
_SHORT_DAYS = {
    "mon": "monday",
    "tue": "tuesday",
    "tues": "tuesday",
    "wed": "wednesday",
    "weds": "wednesday",
    "thu": "thursday",
    "thur": "thursday",
    "thurs": "thursday",
    "fri": "friday",
    "sat": "saturday",
    "sun": "sunday",
}


# Verbs a line starts with ("Send Mara the deck"): never a name, and no help
# telling two things apart.
_VERBS = frozenset(
    [
        "remember",
        "buy",
        "send",
        "get",
        "book",
        "call",
        "check",
        "follow",
        "file",
        "renew",
        "pay",
        "sign",
        "bring",
        "take",
        "meet",
        "read",
        "submit",
        "cancel",
        "order",
        "pick",
        "return",
        "schedule",
        "email",
        "text",
        "ask",
        "tell",
        "write",
        "finish",
        "fix",
        "update",
        "prepare",
        "confirm",
        "register",
        "apply",
        "collect",
        "drop",
        "visit",
        "see",
        "go",
        "make",
        "set",
        "remind",
        "plan",
        "review",
        "look",
        "keep",
        "attend",
        "join",
        "start",
        "stop",
        "move",
        "pack",
        "wish",
    ]
)


# Capitalised words that start a sentence rather than name something.
_STARTERS = _VERBS | frozenset(
    [
        "the",
        "a",
        "an",
        "your",
        "you",
        "i",
        "it",
        "its",
        "this",
        "that",
        "there",
        "these",
        "those",
        "pulse",
        "hermes",
        "today",
        "tomorrow",
        "tonight",
        "don't",
        "reminder",
        "birthday",
        "happy",
        "worth",
        "time",
        "next",
    ]
)


# Words too common to tell two things apart when neither names anyone.
_COMMON = frozenset(
    [
        "user",
        "user's",
        "will",
        "their",
        "they",
        "them",
        "have",
        "with",
        "from",
        "that",
        "this",
        "need",
        "needs",
        "should",
        "would",
        "could",
        "about",
        "before",
        "after",
        "until",
        "when",
        "what",
        "which",
        "there",
        "here",
        "been",
        "being",
        "into",
        "onto",
        "over",
        "your",
        "yours",
        "just",
        "also",
        "still",
        "then",
        "than",
        "more",
        "some",
        "time",
        "today",
        "tomorrow",
        "week",
        "weeks",
        "days",
    ]
)


_ISO_DAY = re.compile(
    r"(?<!\d)\d{4}-(\d{2})-(\d{2})(?:T\d{2}:\d{2}(?::\d{2})?)?(?!\d)"
)  # "2026-11-06T18:00" too


# A clock time ("18:00", "18.00", "6 pm"), a year, or an age ("21st birthday").
_NOT_A_DAY = re.compile(
    r"(?<!\d)\d{1,2}[:.]\d{2}(?!\d)|\b\d{1,2}\s*(?:am|pm|a\.m\.|p\.m\.)(?!\w)|\b\d{4}\b"
    r"|\b\d{1,3}(?:st|nd|rd|th)\s+(?=birthday|anniversary)",
    re.IGNORECASE,
)


def _marks(text: str) -> tuple[list[str], set[str], set[str], set[str]]:
    """What ``text`` names in order (capitalised words, possessive 's dropped), its
    days of the month (1 to 31, "6th" as 6; an ISO date as its day and
    month; years and clock times left out), its other date words (weekdays,
    months) and its longer plain words."""
    text = _ISO_DAY.sub(
        lambda m: (
            f" {int(m.group(2))} {_MONTHS[int(m.group(1)) - 1]} "
            if 1 <= int(m.group(1)) <= 12
            else " "
        ),
        text,
    )
    text = _NOT_A_DAY.sub(" ", text)
    names, days, dates, words = [], set(), set(), set()
    for word in re.findall(r"\w+(?:['\u2019]\w+)?", text):
        bare = re.sub(r"['\u2019]s$", "", word).casefold()
        number = re.fullmatch(r"(\d{1,2})(?:st|nd|rd|th)?", bare)
        if number:
            if 1 <= int(number.group(1)) <= 31:
                days.add(str(int(number.group(1))))
        elif any(char.isdigit() for char in bare):
            continue
        elif bare in _DATE_WORDS and (
            bare != "may" or (word[0] == "M" and bare == word.casefold())
        ):
            dates.add(bare)  # "you may" and "May's birthday" aren't the month
        elif bare in _SHORT_DAYS and word[0].isupper():
            dates.add(_SHORT_DAYS[bare])
        elif word[0].isupper() and bare not in _STARTERS:
            if bare not in names:
                names.append(bare)
        elif len(bare) >= 4 and bare not in _COMMON:
            words.add(bare)
    return names, days, dates, words


def _month_set(dates: set[str]) -> set[int]:
    """The months among ``dates`` ("nov" and "november" alike)."""
    return {
        index
        for index, month in enumerate(_MONTHS)
        for word in dates
        if word == month or (len(word) >= 3 and month.startswith(word))
    }


def same_subject(said: str, text: str) -> bool:
    """Whether ``text`` is about what an earlier card ``said``. It names no
    one the card doesn't, and its first name is the card's first (so Anna
    Ho's birthday isn't Ho's either way round, and Long's isn't Kwan's,
    while "Kwan" is still Kwan Cheung Ho); naming no one, it shares two
    plain words with the card ("renew", "passport"). And it's on the same
    day: the same day of the month when both give one (so a passport on the
    20th isn't a birthday on the 6th, nor the 6th of December the 6th of
    November), else a weekday or month in common
    and a plain word that isn't a verb like "send" (Mara's deck on Friday
    isn't her budget). A capitalised word the other has in lower case
    ("Dentist") isn't a name. Two things for one person on the same day
    count as one until the day before it's due (due_again)."""
    names_a, days_a, dates_a, words_a = _marks(said)
    names_b, days_b, dates_b, words_b = _marks(text)
    # A capitalised word the other text has as a plain word isn't a name
    # ("Dentist appointment for Kwan" and "Kwan's dentist appointment").
    names_a, names_b = (
        [n for n in names_a if n not in words_b],
        [n for n in names_b if n not in words_a],
    )
    if names_b and names_a:
        alike = set(names_b) <= set(names_a) and names_b[0] == names_a[0]
    elif names_b:
        alike = False
    else:
        alike = len((set(names_a) | words_a) & words_b) >= 2
    months_a, months_b = (_month_set(dates_a), _month_set(dates_b))
    if days_a and days_b:  # the 6th of December isn't the 6th of November
        dated = bool(days_a & days_b) and (
            not months_a or not months_b or bool(months_a & months_b)
        )
    else:
        weekdays = (dates_a & dates_b) - set(_MONTHS) - {month[:3] for month in _MONTHS} - {"sept"}
        dated = bool(weekdays or months_a & months_b) and bool((words_a & words_b) - _VERBS)
    return alike and dated

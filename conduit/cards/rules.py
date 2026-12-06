"""Card-specific rules applied after structural normalization."""

from __future__ import annotations

import re
import unicodedata
from typing import Any

from .diff import DIFF_ID
from .values import _is_https, _note

# Each type's own field; a card keeps it and the shared fields, and nothing else.
_TYPE_FIELDS = {
    "map": ("places", "route"),
    "place": ("places",),
    "places": ("places",),
    "stats": ("stats",),
    "chart": ("chart",),
    "weather": ("weather",),
    "comparison": ("options",),
    "steps": ("steps", "needs"),
    "media": ("media",),
    "contact": ("people",),
    "status": ("status",),
    "table": ("table",),
    "timeline": ("timeline",),
    "checklist": ("checklist",),
    "list": ("list", "ranked"),
    "progress": ("progress",),
    "callout": ("callout",),
    "diff": ("diff",),
    "review": ("review",),
    "composed": ("sections",),
}
PLACE_TYPES = ("map", "place", "places")
# The information cards (plugin 0.46+), media and contacts, and statuses
# (0.47+): a Conduit draws each group only when its exchange names it.
INFO_TYPES = ("stats", "chart", "weather", "comparison", "steps")
MEDIA_TYPES = ("media", "contact")
LIVE_TYPES = ("status",)
# Boards (plugin 0.128+): these kinds, more than LEGACY_MAX_CARDS cards in a
# set, a layout and follow-ups.
BOARD_TYPES = ("table", "timeline", "checklist", "list", "progress", "callout")
BOARD_FEATURE = "board-cards"
# Diffs (plugin 0.133+).
DIFF_TYPES = ("diff",)
DIFF_FEATURE = "diff-cards"
# Composed cards, and buttons on any card (plugin 0.140+, issue 1946).
COMPOSED_TYPES = ("composed",)
COMPOSED_FEATURE = "composed-cards"
# Options to look at and mark: a quick pick or a design review (plugin 0.147+).
REVIEW_TYPES = ("review",)
REVIEW_FEATURE = "review-cards"
FEATURE_TYPES = {
    "info-cards": INFO_TYPES,
    "media-cards": MEDIA_TYPES,
    "live-cards": LIVE_TYPES,
    BOARD_FEATURE: BOARD_TYPES,
    DIFF_FEATURE: DIFF_TYPES,
    COMPOSED_FEATURE: COMPOSED_TYPES,
    REVIEW_FEATURE: REVIEW_TYPES,
}
# How many cards a Conduit without boards draws from a set.
LEGACY_MAX_CARDS = 4
# A phone number's characters, and an address with nothing that could end a
# link or a header early, or add a header or recipient to its mailto: link.
_PHONE = re.compile(r"^[0-9+\-(). ]+$")
_EMAIL = re.compile(
    r"^[^@\s<>()\[\]\"'`,;:\\?#%&=]+@[^@\s<>()\[\]\"'`,;:\\?#%&=]+\.[^@\s<>()\[\]\"'`,;:\\?#%&=.]+$"
)


def _apply_rules(
    card: dict[str, Any], raw: dict[str, Any], notes: list[str] | None = None, path: str = "card"
) -> dict[str, Any] | None:
    kind = card["type"]
    if kind not in _TYPE_FIELDS:
        return None
    keep = {"type", "title", "live", "actions", *_TYPE_FIELDS[kind]}
    if kind not in PLACE_TYPES:
        keep.add("source")
    for key in card:
        if key not in keep:
            _note(notes, f"{path}.{key}: not used on a {kind} card, left out")
    card = {key: value for key, value in card.items() if key in keep}
    field = _TYPE_FIELDS[kind][0]
    if field not in card:
        _note(notes, f"{path}.{field}: a {kind} card needs it")
        return None
    # Buttons and fields are checked over the whole card (ids, the one
    # primary), sections first, then the foot's actions.
    controls = _Controls()
    if kind == "composed":
        sections = _composed_rules(card["sections"], controls, f"{path}.sections", notes)
        if not sections:
            _note(notes, f"{path}.sections: no element is left")
            return None
        card["sections"] = sections
    if "actions" in card:
        actions = [
            button
            for index, button in enumerate(card["actions"])
            if _button_rules(button, controls, f"{path}.actions[{index}]", notes)
        ]
        if actions:
            card["actions"] = actions
        else:
            del card["actions"]
    if kind in PLACE_TYPES:
        return _place_rules(card, raw, path, notes)
    if kind == "chart":
        chart = _chart_rules(card["chart"], f"{path}.chart", notes)
        if chart is None:
            _note(
                notes,
                f"{path}.chart: no series has one value per label (a pie needs one, never negative)",
            )
            return None
        card["chart"] = chart
    elif kind == "weather":
        weather = card["weather"]
        if "days" in weather:
            days = [day for day in weather["days"] if day["low"] <= day["high"]]
            if len(days) < len(weather["days"]):
                _note(
                    notes,
                    f"{path}.weather.days: a day's low is above its high, those were left out",
                )
            weather["days"] = days
        for key in ("hours", "days"):
            if key in weather and not weather[key]:
                del weather[key]
        if "source" not in card:
            _note(notes, f"{path}.source: a weather card needs it")
            return None
        if not any(key in weather for key in ("now", "hours", "days")):
            _note(notes, f"{path}.weather: needs now, hours or days")
            return None
    elif kind == "comparison":
        seen = False
        for option in card["options"]:
            if option.get("recommended"):
                if seen:
                    del option["recommended"]
                    _note(
                        notes,
                        f'{path}.options "{option["name"]}".recommended: one option at most, left out',
                    )
                seen = True
    elif kind == "media":
        if "source" not in card:
            _note(notes, f"{path}.source: a media card needs it")
            return None
        # The phone loads media over https only.
        media = [item for item in card["media"] if _is_https(item["url"])]
        if len(media) < len(card["media"]):
            _note(notes, f"{path}.media: an item's url isn't https, those were left out")
        card["media"] = media
        if not card["media"]:
            return None
        for item in card["media"]:
            if (
                item["kind"] == "image" or not _is_https(item.get("artwork", "https://"))
            ) and item.pop("artwork", None) is not None:
                _note(notes, f"{path}.media: artwork goes with video or audio over https, left out")
            if item["kind"] == "image" and item.pop("duration", None) is not None:
                _note(notes, f"{path}.media: an image has no duration, left out")
    elif kind == "contact":
        for person in card["people"]:
            # Named by name: people the schema left out are gone by now.
            who = f'{path}.people "{person["name"]}"'
            if "phone" in person and not _phone_ok(person["phone"]):
                del person["phone"]
                _note(notes, f"{who}.phone: not a phone number, left out")
            if "email" in person and not _EMAIL.match(person["email"]):
                del person["email"]
                _note(notes, f"{who}.email: not an email address, left out")
            # A text goes to their number, or to their email over iMessage,
            # so there's none without either.
            if (
                "phone" not in person
                and "email" not in person
                and person.pop("message", None) is not None
            ):
                _note(notes, f"{who}.message: a text needs their phone number or email, left out")
            # The phone loads photos over https only.
            if "photo" in person and not _is_https(person["photo"]["url"]):
                del person["photo"]
                _note(notes, f"{who}.photo: not https, left out")
    elif kind == "table":
        table = card["table"]
        width = len(table["columns"])
        rows = []
        for row in table["rows"]:
            if len(row) == width:
                rows.append(row)
            else:
                # Rows the schema left out are gone by now, so the row is
                # named by its first cell rather than a place that moved.
                _note(
                    notes,
                    f'{path}.table.rows: the row starting "{row[0] if row else ""}" has {len(row)} cells '
                    f"for {width} columns, left out",
                )
        if not rows:
            return None
        table["rows"] = rows
    elif kind == "checklist":
        seen: set[str] = set()
        items = []
        for item in card["checklist"]:
            key = item["text"].lower()
            if key in seen:
                _note(notes, f'{path}.checklist: "{item["text"]}" is there twice, kept once')
                continue
            seen.add(key)
            items.append(item)
        card["checklist"] = items
    elif kind == "list":
        for item in card["list"]:
            # The phone loads photos over https only. Named by title: items
            # the schema left out are gone by now.
            if "photo" in item and not _is_https(item["photo"]["url"]):
                del item["photo"]
                _note(notes, f'{path}.list "{item["title"]}".photo: not https, left out')
    elif kind == "progress":
        items = [item for item in card["progress"] if item["goal"] > 0]
        if len(items) < len(card["progress"]):
            _note(notes, f"{path}.progress: a goal must be above 0, those without were left out")
        if not items:
            return None
        card["progress"] = items
    elif kind == "diff":
        _diff_rules(card["diff"], f"{path}.diff", notes)
    elif kind == "review":
        review = _review_rules(card["review"], f"{path}.review", notes)
        if review is None:
            return None
        card["review"] = review
    return card


# --- Composed cards: sections of elements, and buttons on any card ------------

# Each element kind's own fields, and those it needs.
_ELEMENT_FIELDS = {
    "text": ("text", "role", "tone"),
    "metric": ("value", "label", "change", "tone"),
    "badge": ("text", "tone"),
    "icon": ("symbol", "tone"),
    "image": ("url", "label"),
    "progress": ("progress", "label", "tone"),
    "divider": (),
    "field": ("id", "input", "label", "value", "lines", "options", "min", "max", "placeholder"),
    "button": ("label", "action", "id", "target", "symbol", "style", "confirm"),
}
_ELEMENT_NEEDS = {
    "text": ("text",),
    "metric": ("value",),
    "badge": ("text",),
    "icon": ("symbol",),
    "image": ("url",),
    "progress": ("progress",),
    "divider": (),
    "field": ("id", "input"),
    "button": ("label", "action"),
}
# Which field fits which input.
_FIELD_EXTRAS = {
    "lines": "text",
    "placeholder": "text",
    "options": "choice",
    "min": "number",
    "max": "number",
}
MAX_FIELDS = 6
# What a field may never ask for: the user's secrets go through their own
# apps, never a card in a chat the model reads.
_SECRET_PARTS = (
    "password",
    "passcode",
    "secret",
    "token",
    "apikey",
    "onetime",
    "privatekey",
    "recoverykey",
    "licensekey",
    "seedphrase",
    "verificationcode",
    "securitycode",
    "authcode",
    "backupcode",
    "passphrase",
    "totp",
    "masterkey",
    "credential",
    "2fa",
    "twofactor",
    "logincode",
    "accesscode",
    "unlockcode",
    "securitykey",
    "resetcode",
    "recoverycode",
    "activationcode",
    "authkey",
    "verificationkey",
    "backupkey",
    # The same in the languages Conduit ships, as a model writes labels in the user's.
    "passwort",
    "kennwort",
    "contraseña",
    "motdepasse",
    "senha",
    "пароль",
    "hasło",
    "şifre",
    "katasandi",
    "パスワード",
    "暗証番号",
    "認証コード",
    "密码",
    "密碼",
    "验证码",
    "驗證碼",
    "비밀번호",
    "인증번호",
    "인증코드",
    "bestätigungscode",
    "verifizierungscode",
    "zugangscode",
    "códigodeverificación",
    "codigodeverificacion",
    "códigodeverificação",
    "codedevérification",
    "codedeverification",
    "codicediverifica",
    "kodeverifikasi",
    "doğrulamakodu",
    "kodweryfikacyjny",
    "кодподтверждения",
    "clavedeacceso",
    "contrasena",
)
_SECRET_WORDS = frozenset(("pin", "otp", "cvv", "cvc", "mfa", "pincode", "mfacode"))
# Letters of any script count, so a label in Japanese or Russian is read too.
_NOT_ALNUM = re.compile(r"[\W_]+")
# Where ASCII letters and digits meet another script's letters, a word splits,
# so "PIN码" reads as pin and 码.
_SCRIPT_SEAM = re.compile(r"(?<=[a-z0-9])(?=[^\x00-\x7f])|(?<=[^\x00-\x7f])(?=[a-z0-9])")
_DATE = re.compile(r"^[0-9]{4}-[0-9]{2}-[0-9]{2}(T[0-9]{2}:[0-9]{2})?$")
_NUMBER = re.compile(r"^-?[0-9]+(\.[0-9]+)?$")
# What an open button may open: web pages and the links iOS hands to Maps,
# Phone, Messages, Mail, Calendar and Reminders.
OPEN_SCHEMES = ("https://", "maps:", "tel:", "sms:", "mailto:", "calshow:", "x-apple-reminderkit:")
_OPEN_BANNED = re.compile(r"[\s\"'`\\<>]")


class _Controls:
    """What a card's buttons and fields have used so far."""

    def __init__(self) -> None:
        self.fields: set[str] = set()
        self.taps: set[str] = set()
        self.primary = False


def _a(word: str) -> str:
    return f"an {word}" if word[:1] in "aeiou" else f"a {word}"


def names_secret(text: str) -> bool:
    """Whether a field's id, label or placeholder asks for a secret."""
    # NFKC first, so full-width letters in PIN read as pin.
    words = _NOT_ALNUM.sub(" ", unicodedata.normalize("NFKC", text).lower()).split()
    joined = "".join(words)
    pieces = [piece for word in words for piece in _SCRIPT_SEAM.sub(" ", word).split()]
    return any(part in joined for part in _SECRET_PARTS) or bool(_SECRET_WORDS.intersection(pieces))


def _real_date(value: str) -> bool:
    """Whether a date value that has the shape is a day on the calendar (and
    its time a time), so the picker shows what a tap sends."""
    if not _DATE.match(value):
        return False
    year, month, day = int(value[0:4]), int(value[5:7]), int(value[8:10])
    if year < 1 or not 1 <= month <= 12:
        return False
    leap = year % 4 == 0 and (year % 100 != 0 or year % 400 == 0)
    days = (31, 29 if leap else 28, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31)[month - 1]
    if not 1 <= day <= days:
        return False
    return len(value) == 10 or (int(value[11:13]) <= 23 and int(value[14:16]) <= 59)


def _composed_rules(
    sections: list[dict[str, Any]], controls: _Controls, path: str, notes: list[str] | None
) -> list[dict[str, Any]]:
    kept = []
    for index, section in enumerate(sections):
        items = []
        for number, element in enumerate(section["items"]):
            element = _element_rules(element, controls, f"{path}[{index}].items[{number}]", notes)
            if element is not None:
                items.append(element)
        if items:
            section["items"] = items
            kept.append(section)
        else:
            _note(notes, f"{path}[{index}]: no element is left, left out")
    return kept


def _element_rules(
    element: dict[str, Any], controls: _Controls, path: str, notes: list[str] | None
) -> dict[str, Any] | None:
    kind = element["kind"]
    fields = _ELEMENT_FIELDS[kind]
    for key in element:
        if key != "kind" and key not in fields:
            _note(notes, f"{path}.{key}: not used on {_a(kind)}, left out")
    element = {key: value for key, value in element.items() if key == "kind" or key in fields}
    for key in _ELEMENT_NEEDS[kind]:
        if key not in element:
            _note(notes, f"{path}.{key}: {_a(kind)} needs it, dropped")
            return None
    if kind == "image" and not _is_https(element["url"]):
        _note(notes, f"{path}.url: not https, dropped")
        return None
    if kind == "field":
        return _field_rules(element, controls, path, notes)
    if kind == "button":
        return element if _button_rules(element, controls, path, notes) else None
    return element


def _field_rules(
    field: dict[str, Any], controls: _Controls, path: str, notes: list[str] | None
) -> dict[str, Any] | None:
    if any(
        isinstance(field.get(key), str) and names_secret(field[key])
        for key in ("id", "label", "placeholder")
    ):
        _note(notes, f"{path}: a card never asks for a password, code or key, dropped")
        return None
    if field["id"] in controls.fields:
        _note(notes, f"{path}.id: another field has it, dropped")
        return None
    if len(controls.fields) == MAX_FIELDS:
        _note(notes, f"{path}: a card has at most {MAX_FIELDS} fields, dropped")
        return None
    kind = field["input"]
    for key, fits in _FIELD_EXTRAS.items():
        if key in field and fits != kind:
            del field[key]
            _note(notes, f"{path}.{key}: goes with a {fits} field, left out")
    if kind == "choice" and "options" not in field:
        _note(notes, f"{path}.options: a choice field needs them, dropped")
        return None
    if kind == "choice":
        # One of each: the phone's picker names its rows by their text.
        options: list[str] = []
        for option in field["options"]:
            if option.lower() in (kept.lower() for kept in options):
                _note(notes, f'{path}.options: "{option}" is there twice, kept once')
                continue
            options.append(option)
        if len(options) < 2:
            _note(notes, f"{path}.options: a choice field needs two different ones, dropped")
            return None
        field["options"] = options
    if "min" in field and "max" in field and field["min"] > field["max"]:
        del field["min"]
        _note(notes, f"{path}.min: above max, left out")
    if "value" in field:
        value = _field_value(field)
        if value is None:
            del field["value"]
            _note(notes, f"{path}.value: not a {kind} value it can hold, left out")
        else:
            field["value"] = value
    controls.fields.add(field["id"])
    return field


def _field_value(field: dict[str, Any]) -> str | None:
    value = field["value"]
    kind = field["input"]
    if kind == "choice":
        return next(
            (option for option in field["options"] if option.lower() == value.lower()), None
        )
    if kind == "toggle":
        return value.lower() if value.lower() in ("on", "off") else None
    if kind == "date":
        return value if _real_date(value) else None
    if kind == "number":
        if not _NUMBER.match(value):
            return None
        number = float(value)
        if ("min" in field and number < field["min"]) or ("max" in field and number > field["max"]):
            return None
    return value


def _button_rules(
    button: dict[str, Any], controls: _Controls, path: str, notes: list[str] | None
) -> bool:
    """Whether a button stays; it's tidied in place."""
    action = button["action"]
    if action == "tap":
        if "id" not in button:
            _note(notes, f"{path}.id: a tap button needs it, dropped")
            return False
        if button.pop("target", None) is not None:
            _note(notes, f"{path}.target: a tap button has none, left out")
        if not plain_message(button["label"]):
            _note(
                notes,
                f'{path}.label: "{button["label"]}" isn\'t a plain message, and a tap sends it, dropped',
            )
            return False
        if button["id"] in controls.taps:
            _note(notes, f"{path}.id: another tap button has it, dropped")
            return False
        controls.taps.add(button["id"])
    else:
        if "target" not in button:
            _note(notes, f"{path}.target: {_a(action)} button needs it, dropped")
            return False
        if button.pop("id", None) is not None:
            _note(notes, f"{path}.id: only a tap button has one, left out")
        target = button["target"]
        if action == "open" and (
            not target.lower().startswith(OPEN_SCHEMES) or _OPEN_BANNED.search(target)
        ):
            _note(
                notes,
                f"{path}.target: not a link it can open (https, maps, tel, sms, mailto, calshow or "
                "x-apple-reminderkit, with no spaces or quotes), dropped",
            )
            return False
        if action == "send" and not plain_message(target):
            _note(notes, f'{path}.target: "{target}" isn\'t a plain message, dropped')
            return False
    if button.get("style") == "primary":
        if controls.primary:
            button["style"] = "plain"
            _note(notes, f"{path}.style: one primary button per card, made plain")
        controls.primary = True
    return True


def plain_message(text: str) -> bool:
    """A message a tap may send as the user's: never a command, a file
    reference or a shell line, so a tap can only ever ask."""
    return not (text[:1] in ("/", "!") or _NEXT_MENTION.search(text) or "`" in text)


def has_actions(card: dict[str, Any]) -> bool:
    """Whether a card holds buttons or fields (composed elements or actions)."""
    return "actions" in card or any(
        element["kind"] in ("field", "button")
        for section in card.get("sections", [])
        for element in section["items"]
    )


def without_actions(card: dict[str, Any], keep: tuple[str, ...] = ()) -> dict[str, Any] | None:
    """The card with no buttons but those whose action is in ``keep``, and no
    fields; a composed card with nothing else left is None."""
    card = dict(card)
    if "actions" in card:
        actions = [button for button in card["actions"] if button["action"] in keep]
        if actions:
            card["actions"] = actions
        else:
            del card["actions"]
    if "sections" in card:
        sections = []
        for section in card["sections"]:
            items = [
                element
                for element in section["items"]
                if element["kind"] != "field"
                and (element["kind"] != "button" or element["action"] in keep)
            ]
            if items:
                sections.append({**section, "items": items})
        if not sections:
            return None
        card["sections"] = sections
    return card


def _diff_rules(diff: dict[str, Any], path: str, notes: list[str] | None = None) -> None:
    """A hunk keeps the lines a patch can hold (+, - or a space first) and
    goes when none is left; a binary file has no lines; an id is the host's."""
    if "id" in diff and not DIFF_ID.fullmatch(diff["id"]):
        del diff["id"]
        _note(notes, f"{path}.id: not an id the host gave, left out")
    for file in diff["files"]:
        if file.get("binary") and file.pop("hunks", None) is not None:
            _note(
                notes,
                f'{path}.files "{file["path"]}".hunks: a binary file shows no lines, left out',
            )
        hunks = []
        for hunk in file.get("hunks", []):
            lines = [line for line in hunk["lines"] if line[:1] in ("+", "-", " ")]
            if len(lines) < len(hunk["lines"]):
                _note(
                    notes,
                    f'{path}.files "{file["path"]}": a line not starting with +, - or a space, left out',
                )
            if lines:
                hunk["lines"] = lines
                hunks.append(hunk)
        if hunks:
            file["hunks"] = hunks
        else:
            file.pop("hunks", None)


REVIEW_ID = re.compile(r"rv-[0-9a-f]{16}")
WORK_REF = re.compile(r"W[0-9]{1,6}")


def _review_rules(
    review: dict[str, Any], path: str, notes: list[str] | None = None
) -> dict[str, Any] | None:
    """A review the host keeps (its id), what it's for, and decisions each
    with two or more options of their own ids, an image's url https."""
    if not REVIEW_ID.fullmatch(review["id"]):
        _note(notes, f"{path}.id: not an id the host gave")
        return None
    if "for" in review and not WORK_REF.fullmatch(review["for"]):
        del review["for"]
        _note(notes, f"{path}.for: not a workstream ref like W3, left out")
    decisions = []
    seen_decisions: set[str] = set()
    for decision in review["decisions"]:
        where = f'{path}.decisions "{decision["id"]}"'
        if decision["id"] in seen_decisions:
            _note(notes, f"{where}: another decision has that id, left out")
            continue
        options = []
        seen_options: set[str] = set()
        recommended = False
        for option in decision["options"]:
            named = f'{where}.options "{option["id"]}"'
            if option["id"] in seen_options:
                _note(notes, f"{named}: another option has that id, left out")
                continue
            if option["kind"] == "image":
                if not _is_https(option.get("url", "")):
                    _note(notes, f"{named}: a picture needs an https url, left out")
                    continue
            elif option.pop("url", None) is not None:
                _note(notes, f"{named}.url: a page has no url, left out")
            if option.get("recommended"):
                if recommended:
                    del option["recommended"]
                    _note(notes, f"{named}.recommended: one option at most, left out")
                recommended = True
            seen_options.add(option["id"])
            options.append(option)
        if len(options) < 2:
            _note(notes, f"{where}: needs two options, left out")
            continue
        # Only a decision kept holds its id: a later one may still use it.
        seen_decisions.add(decision["id"])
        decision["options"] = options
        decisions.append(decision)
    if not decisions:
        _note(notes, f"{path}.decisions: none is left")
        return None
    review["decisions"] = decisions
    return review


# Follow-ups a tap sends as the user's message: never a command, a file

_NEXT_MENTION = re.compile(r"@[\w/.~]")


def _phone_ok(phone: str) -> bool:
    return bool(_PHONE.match(phone)) and 3 <= sum(char.isdigit() for char in phone) <= 20


def _place_rules(
    card: dict[str, Any],
    raw: dict[str, Any],
    path: str = "cards[0]",
    notes: list[str] | None = None,
) -> dict[str, Any]:
    places = card["places"]
    if card["type"] == "place":
        if len(places) > 1:
            _note(notes, f"{path}.places: a place card shows one, the rest were left out")
        card["places"] = places[:1]
    # The phone loads photos over https only.
    for place in card["places"]:
        if "photo" in place and not _is_https(place["photo"]["url"]):
            del place["photo"]
            _note(notes, f'{path}.places "{place["name"]}".photo: not https, left out')
    route = card.pop("route", None)
    # Only a map carries a route (_TYPE_FIELDS), so this is for maps alone.
    if route is not None:
        given = raw.get("places")
        survived = isinstance(given, list) and len(given) == len(places)
        to, start = route["to"], route.get("from")
        if (
            survived
            and to < len(places)
            and (start is None or (start < len(places) and start != to))
        ):
            card["route"] = route
        else:
            _note(notes, f"{path}.route: its places aren't all there, left out")
    return card


def _chart_rules(
    chart: dict[str, Any], path: str = "cards[0].chart", notes: list[str] | None = None
) -> dict[str, Any] | None:
    count = len(chart["labels"])
    series = [line for line in chart["series"] if len(line["values"]) == count]
    if chart["kind"] == "pie":
        series = series[:1]
        if series and any(value < 0 for value in series[0]["values"]):
            series = []
    if not series:
        return None
    if len(series) < len(chart["series"]):
        dropped = len(chart["series"]) - len(series)
        _note(
            notes,
            f"{path}.series: {dropped} without one value per label (a pie shows one) left out",
        )
    chart["series"] = series
    return chart

"""Recognize Hermes room prompts and scrub text shared in rooms."""

from __future__ import annotations

import re
from typing import Any

# Credential-shaped text kept out of a room reply: it leaves this host for
# everyone in the room. Shapes with a fixed prefix only, so ordinary words
# and ids stay as they are.
REDACTED = "[credential removed]"

_CREDENTIALS = (
    re.compile(
        r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?(?:-----END [A-Z0-9 ]*PRIVATE KEY-----|\Z)"
    ),
    re.compile(r"\bsk-(?:[A-Za-z0-9]+-){0,3}[A-Za-z0-9_-]{16,}"),
    re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}|\bgithub_pat_[A-Za-z0-9_]{20,}"),
    re.compile(r"\bxox[abposr]-[A-Za-z0-9-]{10,}"),
    re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b"),
    re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}"),
    re.compile(r"\bAIza[0-9A-Za-z_-]{35}"),
    re.compile(r"\bxai-[A-Za-z0-9]{32,}"),
)

_BEARER = re.compile(r"\b(Bearer\s+)[A-Za-z0-9._~+/-]{16,}=*", re.IGNORECASE)

# The lines of Hermes' room prompt (hosted_room_discussion._build_prompt): a
# message starts with one of these, and a line of a message that doesn't is
# its text going on.
_PROMPT_LINE = re.compile(
    r"  (?:User \(user\): |@[A-Za-z0-9][A-Za-z0-9._:-]*: |\[Earlier content omitted)"
)

_PROMPT_START = "New messages in this thread since your last turn (oldest first):"

_PROMPT_RULES = "Rules for this Discussion:"

_PROMPT_OMITTED = "  [Earlier content omitted"


def is_room_prompt(prompt: Any) -> bool:
    """Whether ``prompt`` is Hermes' room prompt, whose messages claimed reads."""
    return isinstance(prompt, str) and _PROMPT_START in prompt.split("\n")


# Hermes' routing prompt for a room's lead (gateway/hosted_room_lead.py
# routing_prompt): the header naming the lead on its first line, and its
# instruction (_ROUTING_INSTRUCTIONS) on a line of its own.
LEAD_ROUTING_MARK = "You are the lead of this room. A message arrived that names nobody"

_LEAD_HEADER = re.compile(r'\[Discussion: ".*"\] You are @\S+, the lead of this room\.')


def is_lead_routing_prompt(prompt: Any) -> bool:
    """Whether ``prompt`` is the turn where a room's lead picks who takes a
    message that names nobody. Hermes writes the header; the message sits
    between it and the instruction, so a participant quoting the
    instruction in an ordinary turn's message doesn't make that turn one."""
    if not isinstance(prompt, str):
        return False
    lines = prompt.strip().split("\n")
    return _LEAD_HEADER.fullmatch(lines[0].strip()) is not None and any(
        line.startswith(LEAD_ROUTING_MARK) for line in lines[1:]
    )


def claimed(prompt: Any, name: str) -> list[str]:
    """The messages of a room prompt any line of which says it's ``name``'s
    (starts "<name>: ", as room_posts names a post's lines), whoever's
    message it is, as its text with those names taken off."""
    return [text for text, _ in _claimed(prompt, name)]


def _claimed(prompt: Any, name: str) -> list[tuple[str, bool]]:
    """claimed's messages, each with whether it's the one Hermes cut to fit
    the prompt (the last, right after its "[Earlier content omitted" line)."""
    if not isinstance(prompt, str) or not name:
        return []
    lines = prompt.split("\n")
    try:
        start = lines.index(_PROMPT_START) + 1
    except ValueError:
        return []
    # The messages run to Hermes' rules, the prompt's last block: a message
    # can hold a blank line, or one that reads like the rules' heading.
    end = len(lines)
    for index in range(len(lines) - 1, start, -1):
        if lines[index] == _PROMPT_RULES and lines[index - 1] == "":
            end = index - 1
            break
    section = lines[start:end]
    while section and section[-1] == "":
        section.pop()
    messages: list[tuple[bool, list[str]]] = []
    for line in section:
        header = _PROMPT_LINE.match(line)
        if header:
            messages.append((line.startswith(_PROMPT_OMITTED), [line[header.end() :]]))
        elif messages:
            messages[-1][1].append(line)
    prefix = f"{name}: "
    found = []
    for index, (_, message) in enumerate(messages):
        if any(part.startswith(prefix) for part in message):
            cut = index == len(messages) - 1 and index > 0 and messages[index - 1][0]
            found.append(
                (
                    "\n".join(
                        part[len(prefix) :] if part.startswith(prefix) else part for part in message
                    ),
                    cut,
                )
            )
    return found


def forged(prompt: Any, name: str, sent: Any) -> list[str]:
    """The messages of a room prompt that say they're ``name``'s but aren't
    one of ``sent``, each sent text answering for one message. The message
    Hermes cut to fit the prompt counts as sent when a sent text starts with
    it."""
    texts = [text for text in sent or () if isinstance(text, str)]
    return forged_keys(prompt, name, list(enumerate(texts)))[0]


def forged_keys(prompt: Any, name: str, sent: list[tuple[Any, str]]) -> tuple[list[str], list[Any]]:
    """forged, over ``sent`` as (key, text) pairs: the forged messages, and
    the keys of the sent texts that answered for the others."""
    texts = list(sent)
    found, used = [], []
    for message, cut in _claimed(prompt, name):
        match = next((index for index, (_, text) in enumerate(texts) if text == message), None)
        if match is None and cut and len(message) >= 32:
            match = next(
                (index for index, (_, text) in enumerate(texts) if text.startswith(message)), None
            )
        if match is None:
            found.append(message)
        else:
            used.append(texts.pop(match)[0])
    return found, used


def scrub(text: str) -> str:
    """``text`` with credential-shaped strings replaced."""
    for pattern in _CREDENTIALS:
        text = pattern.sub(REDACTED, text)
    return _BEARER.sub(lambda match: match.group(1) + REDACTED, text)

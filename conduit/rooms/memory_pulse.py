"""Identify Pulse's own turns and exclude them from memory snapshots."""

from __future__ import annotations

import hashlib
import logging
import re
import sqlite3
import time
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

# Hermes' own budget for a read-only reader (hermes_state): a rollback-journal
# store keeps readers waiting while another process commits, and a WAL
# writer's checkpoint shows them "disk I/O error" for a few milliseconds.
READ_TIMEOUT = 5.0

READ_RETRIES, READ_RETRY_PAUSE = 3, 0.05

# Pulse's store in a profile's home (pulse_store.DB_NAME), and the tag every
# attempt's text holds (pulse_delivery.new_tag: "p", 8 hex digits, "-", the
# attempt's number). Every ask names Pulse (pulse.pre_llm_call reads only those).
PULSE_DB = "conduit-pulse.db"

PULSE_TAG = re.compile(r"\bp[0-9a-f]{8}-[0-9]+\b")

PULSE_NAME = "Pulse"

# A whole text shorter than this (a delivery check's line) is easy to quote,
# so only the ask itself matches it, by its digest.
QUOTABLE = 500

_pulse_unread_count = 0


def pulse_asks(home: Any, texts: list[Any]) -> list[bool]:
    """Which of ``texts`` are Pulse's own asks: each holds the whole text of
    an attempt the profile's Pulse store sent. Anything unreadable counts as
    no, so a turn is only kept from the provider when it is surely Pulse's."""
    flags = [False] * len(texts)
    tags = {
        index: set(PULSE_TAG.findall(text))
        for index, text in enumerate(texts)
        if isinstance(text, str) and PULSE_NAME in text
    }
    tags = {index: found for index, found in tags.items() if found}
    if not tags or home is None:
        return flags
    path = Path(home) / PULSE_DB
    wanted = sorted(set().union(*tags.values()))
    for attempt in range(READ_RETRIES + 1):
        try:
            if not path.exists():
                return flags
            sent = _sent(path, wanted)
            break
        except Exception as error:
            if attempt == READ_RETRIES or "disk i/o error" not in str(error).lower():
                _pulse_unread()
                return flags
            time.sleep(READ_RETRY_PAUSE)
    for index, found in tags.items():
        flags[index] = any(_sent_as(sent[tag], texts[index]) for tag in found if tag in sent)
    return flags


def _sent(path: Path, wanted: list[str]) -> dict[str, tuple[Any, Any]]:
    """Each wanted tag's stored text and digest, from Pulse's store, read-only."""
    conn = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True, timeout=READ_TIMEOUT)
    try:
        columns = {str(row[1]) for row in conn.execute("PRAGMA table_info(attempts)")}
        digest = "text_sha" if "text_sha" in columns else "''"
        sent: dict[str, tuple[Any, Any]] = {}
        for start in range(0, len(wanted), 500):
            chunk = wanted[start : start + 500]
            sent.update(
                (tag, (text, sha))
                for tag, text, sha in conn.execute(
                    f"SELECT tag, text, {digest} FROM attempts WHERE tag IN ({','.join('?' * len(chunk))})",
                    chunk,
                ).fetchall()
            )
        return sent
    finally:
        conn.close()


def _sent_as(sent: tuple[Any, Any], text: str) -> bool:
    """Whether ``text`` is the attempt's ask. While Pulse keeps the attempt's
    whole text, the ask holds it. Once Pulse has cut a finished attempt to its
    first line (pulse_store.trim_finished), only the digest kept of the whole
    text can say, so a user quoting that first line isn't taken for Pulse (an
    attempt cut before digests were kept has none to match). A store Pulse
    hasn't opened since digests came matches by text, as before."""
    whole, digest = sent
    if not isinstance(whole, str) or not whole:
        return False
    # Hermes strips the text it hands a provider as the last message, so the
    # ask then holds the attempt's text without the whitespace around it. A
    # digest is of the stripped text (pulse_store.text_digest), or of the
    # whole one for an attempt stored before 0.153.4: once that one is cut,
    # the stripped ask matches it with the newline its text ended with put back.
    if not isinstance(digest, str) or not digest:
        return whole.strip() in text
    if digest in (_digest(whole), _digest(whole.strip())) and len(whole) >= QUOTABLE:
        return whole.strip() in text
    return digest in (_digest(text), _digest(text.strip()), _digest(text + "\n"))


def _digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", "surrogatepass")).hexdigest()


def _pulse_unread() -> None:
    """Warns on the first failure and every 100th after: Pulse's turns then
    reach the memory provider as Hermes sends them, which an operator should see."""
    global _pulse_unread_count
    _pulse_unread_count += 1
    if _pulse_unread_count % 100 == 1:
        logger.warning(
            "conduit_push: couldn't read Pulse's store to tell its turns from the user's (%d times "
            "so far); until it can be read, Pulse's turns are saved into the memory provider",
            _pulse_unread_count,
            exc_info=True,
        )
    else:
        logger.debug("conduit_push: couldn't read Pulse's store", exc_info=True)


def without_pulse(home: Any, messages: Any) -> Any:
    """``messages`` with Pulse's turns left out: each of its asks and what
    followed it (the reply, its tool calls) up to the next user message. The
    list itself when nothing in it is Pulse's."""
    if not isinstance(messages, list) or not messages:
        return messages
    asks = [
        i for i, row in enumerate(messages) if isinstance(row, dict) and row.get("role") == "user"
    ]
    flags = pulse_asks(home, [messages[i].get("content") for i in asks])
    if not any(flags):
        return messages
    pulse = {i for i, flag in zip(asks, flags, strict=False) if flag}
    kept, skipping = [], False
    for index, row in enumerate(messages):
        if isinstance(row, dict) and row.get("role") == "user":
            skipping = index in pulse
        if not skipping:
            kept.append(row)
    return kept

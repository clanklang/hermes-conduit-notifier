"""Summarize tool arguments without recording credentials."""

from __future__ import annotations

import json
import re
from typing import Any


def _summary(args: Any) -> str:
    """A step's arguments in a line, with credential-shaped text masked."""
    return _masked(_raw_summary(args))


# An Authorization header's credential, and any long token-like run: masked
# whole by the plugin itself before Hermes' redactor sees the text.
_AUTH_HEADER = re.compile(r"(?i)(authorization[\"']?\s*[:=]\s*[\"']?(?:[a-z]+\s+)?)[^\s\"',]{8,}")
# A bearer credential: one with a digit from 8 characters, any from 16, so
# prose ("bearer tokens") stays as written.
_BEARER = re.compile(
    r"(?i)\b(bearer\s+)(?:(?=\S*\d)[A-Za-z0-9_\-+/=.~]{8,}|[A-Za-z0-9_\-+/=.~]{16,})"
)
_TOKENISH = re.compile(r"[A-Za-z0-9_\-+/=.~]{24,}")
# A long run made of words stays: a path, a file or a branch name, whose
# pieces are short words or numbers (the workstream
# needs them to carry on). A token has a long piece or one of letters and
# digits mixed any other way; a hash is one long piece and a UUID's pieces mix them, so
# both are masked too. A run of only punctuation (a line of dots) stays.
_RUN_PIECES = re.compile(r"[/._~\-]+")
# A word, a number, or a word with a short number after it (python3, v2,
# x64, sha256), or one ending in "++" (a C++ include path's c++); letters
# and digits mixed any other way read as a token.
_WORD_PIECE = re.compile(r"[A-Za-z]+[0-9]{0,5}(?:\+\+)?|[0-9]+")


def _plugin_masked(text: str) -> str:
    """``text`` with the credentials the plugin's own patterns know masked
    whole: an Authorization header's value, a bearer token, a long
    token-like run."""
    text = _AUTH_HEADER.sub(lambda m: f"{m.group(1)}***", text)
    text = _BEARER.sub(lambda m: f"{m.group(1)}***", text)
    return _TOKENISH.sub(
        lambda m: (
            m.group(0)
            if _worded(m.group(0)) or not re.search(r"[A-Za-z0-9]", m.group(0))
            else "***"
        ),
        text,
    )


def _worded(run: str) -> bool:
    pieces = [piece for piece in _RUN_PIECES.split(run) if piece]
    return bool(pieces) and all(
        len(piece) <= 16 and _WORD_PIECE.fullmatch(piece) for piece in pieces
    )


def _masked(text: str) -> str:
    """Text with credentials masked whole, for a hand-off and the steps
    shown with it (issue 2542). Hermes' redactor shows a token's first 6
    and last 4 characters and leaves an unprefixed one alone, so the plugin
    masks auth headers and long token-like runs first; the redactor, where
    there is one, then catches what it knows by name (``api_key=...``), on
    even when the host turned redaction off, and with its sentinel rather
    than a head and tail where this Hermes has one."""
    text = _plugin_masked(text)
    try:
        from agent.redact import redact_sensitive_text  # ty: ignore[import-not-found]
    except Exception:
        return text
    for kwargs in ({"force": True, "file_read": True, "secret_file": True}, {"force": True}, {}):
        try:
            return redact_sensitive_text(text, **kwargs)
        except TypeError:
            continue  # an older Hermes without these options
        except Exception:
            return text
    return text


def _raw_summary(args: Any) -> str:
    if isinstance(args, dict):
        for key in ("command", "path", "query", "url", "name", "action"):
            value = args.get(key)
            if isinstance(value, str) and value.strip():
                return f"{key}: {value.strip()}"
        try:
            return json.dumps(args, ensure_ascii=False, default=str)
        except (TypeError, ValueError):
            return ""
    return str(args or "")

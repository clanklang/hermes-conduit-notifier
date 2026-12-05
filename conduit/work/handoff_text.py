"""Render the steps and results passed from a quick turn to a workstream."""

from __future__ import annotations

import itertools
import json
import logging
import re
from typing import Any

from .step_summaries import _masked
from .work_text import _cut

logger = logging.getLogger("hermes.plugins.conduit_push")


HANDOFF_RESULTS_CHARS = 6000

HANDOFF_RESULT_CHARS = (200, 1500)  # of one step's result, at least and at most


def _cut_keeping_lines(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


# Argument names whose values a hand-off leaves out of the workstream's
# instructions, which are kept and shown in its chat.
# Matched against the name's words (snake, kebab or camel case), so "author"
# or "tokenizer" keep their values while "x-api-key" and "oauthToken" don't.
_SECRET_WORDS = frozenset(
    {
        "token",
        "tokens",
        "secret",
        "secrets",
        "password",
        "passwords",
        "passwd",
        "passphrase",
        "pwd",
        "auth",
        "authn",
        "authz",
        "authorization",
        "authentication",
        "oauth",
        "credential",
        "credentials",
        "cookie",
        "cookies",
        "apikey",
        "apikeys",
        "bearer",
        "jwt",
        "signature",
        "signatures",
        "passcode",
        "passcodes",
        "otp",
        "otps",
        "totp",
        "pin",
        "pins",
        "pincode",
        "mfacode",
        "cvv",
        "cvc",
        "mfa",
    }
)

_SECRET_PAIRS = frozenset(
    (first, key) for first in ("api", "private", "access", "secret") for key in ("key", "keys")
) | {("client", "secret")}

# One-word spellings: "usercredentials", "secretkey", "privatekeys",
# "sessioncookie", "dbpasswd".
_SECRET_ENDINGS = (
    "token",
    "tokens",
    "secret",
    "secrets",
    "password",
    "passwords",
    "passwd",
    "passphrase",
    "passcode",
    "passcodes",
    "credential",
    "credentials",
    "cookie",
    "cookies",
)

_SECRET_COMPOUNDS = frozenset(
    {
        "apikey",
        "privatekey",
        "secretkey",
        "accesskey",
        "masterkey",
        "authkey",
        "securitykey",
        "signingkey",
        "encryptionkey",
        "recoverykey",
        "sessionkey",
        "licensekey",
        "verificationkey",
        "backupkey",
    }
)


def _secret_arg(name: Any) -> bool:
    """Whether an argument's name says its value is a credential."""
    words = [word.lower() for word in re.findall(r"[A-Z]+(?![a-z])|[A-Z]?[a-z]+|\d+", str(name))]
    return any(
        word in _SECRET_WORDS
        or word.endswith(_SECRET_ENDINGS)
        or word.removesuffix("s") in _SECRET_WORDS
        or word.removesuffix("s") in _SECRET_COMPOUNDS
        for word in words
    ) or any(pair in _SECRET_PAIRS for pair in itertools.pairwise(words))


def _without_secret_args(value: Any) -> Any:
    """``value`` with secret-named arguments' values left out, nested ones
    too, and credentials inside the rest masked (a command's bearer header).
    Each value is masked on its own, so Hermes' redactor never masks the
    "(left out)" that says a secret-named one was dropped."""
    if isinstance(value, dict):
        return {
            key: "(left out)" if _secret_arg(key) else _without_secret_args(item)
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [_without_secret_args(item) for item in value]
    if isinstance(value, str):
        return _masked(value)
    return value


def _step_line(name: str, args: Any) -> str:
    """One step a quick turn took, for the workstream it hands on to."""
    args = _without_secret_args(args)
    try:
        shown = json.dumps(args, ensure_ascii=False, sort_keys=True) if args else ""
    except (TypeError, ValueError):
        shown = _masked(str(args))
    return _cut(f"{name} {shown}".strip(), 300)


# Hermes' wrapper on a scheduled job's output delivered into a Bot Chat
# (cron/scheduler_delivery.py's bot_chat_message).
_CRON_WRAPPER = re.compile(r'\A\s*\[Cronjob "(?P<job>[^\n]*?)" output\b[^\]]*\]\s*')

# How long a hand-off waits for Hermes' title model before it takes the
# ask's first words (issue desktop#1071).
HANDOFF_TITLE_SECONDS = 8.0


def _model_title(ask: str, steps: str) -> str:
    """A hand-off's title from Hermes' title model (auxiliary.title_generation),
    read from the whole ask and the steps taken, since people rarely open
    with the point, a spoken ask least of all (desktop#1071). Asked before
    the workstream starts, so its card never renames itself; "" when Hermes
    has no title model, it's turned off, or it fails or is slow. A
    scheduled job's output keeps its job-named title."""
    if _CRON_WRAPPER.match(ask):
        return ""
    try:
        from agent.title_generator import generate_title  # ty: ignore[import-not-found]
    except Exception:
        return ""
    text = ask.strip() + (f"\n\nSteps taken so far:\n{steps}" if steps else "")
    try:
        title = generate_title(text, timeout=HANDOFF_TITLE_SECONDS)
    except Exception:
        logger.debug("conduit_push: no model title for a hand-off", exc_info=True)
        return ""
    title = " ".join(title.split()) if isinstance(title, str) else ""
    return _cut(title, 60) if title else ""


def _hand_off_title(ask: str) -> str:
    """A hand-off's title: the ask's first words. A scheduled job's output
    leaves out Hermes' wrapper, the same on every delivery, and names the job
    instead, so its hand-offs don't all read "[Cronjob ... scheduled job,"
    (issue 2521)."""
    found = _CRON_WRAPPER.match(ask)
    if found is None:
        return _cut(" ".join(ask.split()[:6]), 60)
    job = " ".join(found["job"].split()) or "Scheduled job"
    words = " ".join(ask[found.end() :].split()[:6])
    return _cut(f"{job}: {words}" if words else job, 60)


def _returned(did: list[list[Any]]) -> str:
    """What a quick turn's steps returned, numbered as the steps are, for the
    workstream it hands on to: each cut to its share of HANDOFF_RESULTS_CHARS
    (``_result_kept`` masked its credentials before any cut). Nothing when no result was kept (a Hermes with no
    post_tool_call)."""
    kept = [(n, step[1], step[2]) for n, step in enumerate(did, 1) if step[1]]
    if not kept:
        return ""
    least, most = HANDOFF_RESULT_CHARS
    each = max(least, min(most, HANDOFF_RESULTS_CHARS // sum(count for _, _, count in kept)))
    # A tool_call batch's one answer holds all of its calls': named for them
    # all, with their share, so none of them reads as missing.
    return "\n".join(
        f"{n}{f' to {n + count - 1}' if count > 1 else ''}. «{_cut(result, each * count)}»"
        for n, result, count in kept
    )


# What's read of a step's result, and what's kept of it for a hand-off.
_RESULT_READ_CHARS = 200_000

_RESULT_KEPT_CHARS = 4 * HANDOFF_RESULT_CHARS[1]


def _result_kept(result: Any) -> str:
    """A step's result as a hand-off keeps it: credentials masked before
    it's cut, so no cut leaves the start of one unmasked, and cut with its
    mark, so a result that fits its share later still shows it isn't whole."""
    if isinstance(result, str):
        text = result
    else:
        try:
            text = json.dumps(result, ensure_ascii=False)
        except (TypeError, ValueError):
            text = str(result)
    if len(text) > _RESULT_READ_CHARS:
        # Too long to mask whole: its last word, which the cut may have
        # split, goes; one unbroken run (a blob) keeps its start.
        text = text[:_RESULT_READ_CHARS]
        words = text.split()
        text = (text if words == [text] else " ".join(words[:-1])) + " …"
    return _cut(_masked(text), _RESULT_KEPT_CHARS)

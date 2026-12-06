"""Call card publication, retention, and per-device rendering."""

from __future__ import annotations

import re
import secrets
from collections.abc import Callable
from typing import Any

from .protocol import (
    _PROMPT_ID,
    CARD_TTL_S,
    HOUR_S,
    MAX_CARD_MARKDOWN_CHARS,
    MAX_CARD_TITLE_CHARS,
    MAX_CARDS,
    SHOW_DEVICE_RECENT_S,
    SHOW_FEATURE,
    PresentError,
    StateLock,
    _line,
    _session_key,
    _text,
)


def show_card(
    locked: StateLock,
    clock: Callable[[], float],
    schema_for_store: Callable[[], Any],
    cards_per_hour: int,
    title: Any,
    markdown: Any,
    *,
    session_id: Any = None,
    cards: Any = None,
    markdown_is_fallback: bool = False,
    layout: str | None = None,
) -> dict[str, Any]:
    """Keeps a card for the screen of the user's voice call. ``cards``
    are rich cards, already normalized; ``markdown`` is what shows where
    they can't be drawn (``markdown_is_fallback``: only there, it's the
    cards' own text). ``layout`` "tabs" shows the cards one at a time.
    Raises PresentError when it won't."""
    clean_title = _line(title, MAX_CARD_TITLE_CHARS + 1)
    if not clean_title:
        raise PresentError("no_title", "Give a short title, a few words.")
    if len(clean_title) > MAX_CARD_TITLE_CHARS:
        raise PresentError("too_long", f"title is at most {MAX_CARD_TITLE_CHARS} characters.")
    body = _text(markdown, MAX_CARD_MARKDOWN_CHARS + 1)
    if not body:
        raise PresentError("no_markdown", "Give what to show, as Markdown.")
    if len(body) > MAX_CARD_MARKDOWN_CHARS:
        raise PresentError("too_long", f"markdown is at most {MAX_CARD_MARKDOWN_CHARS} characters.")
    schema = schema_for_store()
    rich = schema.normalize_cards(cards) if schema else []
    with locked() as state:
        now = clock()
        if not _shows_cards(state, now):
            raise PresentError(
                "no_device", "No Conduit that shows cards has connected to this Hermes profile yet."
            )
        recent = [at for at in state["shown"] if now - at < HOUR_S]
        if len(recent) >= cards_per_hour:
            raise PresentError("rate_limited", "Too many cards this hour. Say it instead.")
        created = int(now)
        card = {
            "id": secrets.token_urlsafe(12),
            "title": clean_title,
            "markdown": body,
            "session_id": _session_key(session_id),
            "created_at": created,
            "expires_at": created + CARD_TTL_S,
        }
        if rich:
            card["cards"] = rich
            if markdown_is_fallback:
                card["fallback"] = True
            if layout == "tabs" and len(rich) > 1:
                card["layout"] = "tabs"
        # A card with a live name replaces the conversation's earlier
        # card of that name; the cards shown beside it stay.
        live = {item["live"] for item in rich if "live" in item}
        if live:
            state["cards"] = [
                kept
                for kept in (
                    _without_live(old, live, card["session_id"], schema) for old in state["cards"]
                )
                if kept is not None
            ]
        state["cards"] = (state["cards"] + [card])[-MAX_CARDS:]
        state["shown"] = ([*recent, now])[-cards_per_hour:]
        return dict(card)


def _for_device(
    card: dict[str, Any], features: list[str], schema_for_store: Callable[[], Any]
) -> dict[str, Any]:
    """A copy of the card for one phone: one that doesn't draw some kinds of
    card (it doesn't name their feature) gets the rest, with the Markdown
    shown (it covers what was left out), or just the Markdown when nothing
    else is left."""
    card = dict(card)
    schema = schema_for_store()
    if not card.get("cards") or schema is None:
        return card
    hidden = {
        kind
        for feature, kinds in schema.FEATURE_TYPES.items()
        if feature not in features
        for kind in kinds
    }
    kept = [rich for rich in card["cards"] if rich.get("type") not in hidden]
    if schema.BOARD_FEATURE not in features:
        # A phone from before boards draws a stack of four at most.
        card.pop("layout", None)
        kept = kept[: schema.LEGACY_MAX_CARDS]
    if len(kept) == len(card["cards"]):
        return card
    if kept:
        card["cards"] = kept
    else:
        card.pop("cards")
    card.pop("fallback", None)
    return card


def _open_fence(text: str) -> str | None:
    """The fence a Markdown text leaves open at its end, if any; a composed
    card's mono element (inline code fenced on its own line, opened and
    closed there) is no fence. card_schema.open_fence reads the same (this
    module can't count on card_schema loading); a test holds them together."""
    fence = None
    for line in text.split("\n"):
        run = re.match(r"`{3,}", line)
        if not run:
            continue
        rest = line[len(run.group()) :]
        if fence is None:
            if not (rest.strip() and rest.rstrip().endswith(run.group())):
                fence = run.group()
        elif run.group() == fence and not rest.strip():
            fence = None
    return fence


def clip_markdown(text: str) -> str:
    """Markdown cut at a line to fit a card, closing a code block the cut
    lands in."""

    def at_line(limit: int) -> str:
        cut = text[:limit]
        return cut[: cut.rfind("\n")] if "\n" in cut else cut

    if len(text) <= MAX_CARD_MARKDOWN_CHARS:
        return text
    cut = at_line(MAX_CARD_MARKDOWN_CHARS)
    if _open_fence(cut) is None:
        return cut
    # Room for the longest fence the text could leave open.
    longest = max((len(run) for run in re.findall(r"`{3,}", text)), default=3)
    cut = at_line(MAX_CARD_MARKDOWN_CHARS - 1 - longest)
    fence = _open_fence(cut)
    return cut if fence is None else f"{cut}\n{fence}"


def _without_live(
    old: dict[str, Any], live: set[str], session: str, schema: Any
) -> dict[str, Any] | None:
    """``old`` without its rich cards of a name in ``live`` when it's from
    ``session``, or None when it held only those. Markdown that was just
    the cards' text is redone from the ones left; Markdown the agent gave
    stays."""
    cards = old.get("cards", [])
    kept = [item for item in cards if item.get("live") not in live]
    if old.get("session_id") != session or len(kept) == len(cards):
        return old
    if not kept:
        return None
    if not old.get("fallback"):
        return {**old, "cards": kept}
    markdown = clip_markdown(schema.fallback_markdown(kept))
    return {**old, "cards": kept, "markdown": markdown} if markdown else None


def _shows_cards(state: dict[str, Any], now: float) -> bool:
    return any(
        SHOW_FEATURE in device["features"] and now - device["seen_at"] < SHOW_DEVICE_RECENT_S
        for device in state["devices"].values()
    )


def _card(raw: Any, now: float, schema_for_store: Callable[[], Any]) -> dict[str, Any] | None:
    """A well-formed card from disk, cleaned again, or None when it's
    malformed or past its time."""
    if not isinstance(raw, dict):
        return None
    card_id, created, expires = raw.get("id"), raw.get("created_at"), raw.get("expires_at")
    if (
        not isinstance(card_id, str)
        or not _PROMPT_ID.match(card_id)
        or not all(
            isinstance(value, int) and not isinstance(value, bool) for value in (created, expires)
        )
        # No longer-lived card than the tool makes, even hand-edited.
        or not 0 < expires - created <= CARD_TTL_S
        or now >= expires
    ):
        return None
    title = _line(raw.get("title"), MAX_CARD_TITLE_CHARS)
    markdown = _text(raw.get("markdown"), MAX_CARD_MARKDOWN_CHARS)
    if not title or not markdown:
        return None
    card = {
        "id": card_id,
        "title": title,
        "markdown": markdown,
        "session_id": _session_key(raw.get("session_id")),
        "created_at": created,
        "expires_at": expires,
    }
    schema = schema_for_store()
    rich = schema.normalize_cards(raw.get("cards")) if schema else []
    if rich:
        card["cards"] = rich
        if raw.get("fallback") is True:
            card["fallback"] = True
        if raw.get("layout") == "tabs" and len(rich) > 1:
            card["layout"] = "tabs"
    return card

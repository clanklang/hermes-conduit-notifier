"""Links to workstream sessions in Conduit and Hermes Desktop."""

import re
import sqlite3
from typing import Any
from urllib.parse import quote, unquote

from . import work_store


def _link(ref: str, session_id: str, profile: Any) -> str:
    """The chat's link in the app, on the bot's own profile (Conduit
    switches to it first, as for a notification), then Hermes Desktop's
    session reference (``@session:<profile>/<id>``, the profile left out for
    the launch one), which Desktop draws as a chip that opens the workstream
    by its id, joined to it while it runs, approval card and all. Conduit
    reads the first and leaves the second out of the reply."""
    named = isinstance(profile, str) and profile
    query = f"?profile={quote(profile, safe='')}" if named else ""
    link = f"[Open {ref}](conduit://session/{quote(session_id, safe='')}{query})"
    secondary = named and profile != "default"
    # Only a reference Desktop reads whole: Hermes' ids and profile names.
    if not _DESKTOP_ID.fullmatch(session_id) or (
        secondary and not _DESKTOP_PROFILE.fullmatch(profile)
    ):
        return link
    return (
        f"{link} @session:{profile}/{session_id}" if secondary else f"{link} @session:{session_id}"
    )


_DESKTOP_ID = re.compile(r"[A-Za-z0-9_](?:[A-Za-z0-9_.:-]{0,126}[A-Za-z0-9_])?")
_DESKTOP_PROFILE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}")

_APP_LINK = re.compile(r"\[([^\]\n]*)\]\(conduit://session/([^)?\s]+)(?:\?[^)\s]*)?\)")
_LINK_PROFILE = re.compile(r"[?&]profile=([^&)\s]+)")
_LINK_REF = re.compile(r"\s*(?:Open\s+)?(W\d+)\b", re.IGNORECASE)
# Desktop's reference the bot wrote after the link: after spaces, a dash, a
# comma, a colon or an opening bracket, or on the next line.
_WRITTEN_REF = re.compile(
    r"[\s,:(—\u2013-]{0,6}@session:(?:([A-Za-z0-9][A-Za-z0-9_-]{0,63})/)?([A-Za-z0-9_.:-]+)"
)


def mend_links(text: str, store: work_store.Store, profile: str) -> str | None:
    """A reply with each link to one of this bot's workstreams put back as
    ``_link`` writes it, else None. A bot that words the link its own way
    ("[W7: Provision the LXC](conduit://session/…)", Zhongli 2026-11-07)
    gets no work card in Conduit, which reads "[Open W7](…)": the rule asks
    for it as written, and this holds it when a model doesn't. Desktop's
    @session reference goes after it when the bot left it out; one it wrote
    stays. A link to any other chat stays as written."""
    out: list[str] = []
    last = 0
    changed = False
    for match in _APP_LINK.finditer(text):
        written_id = unquote(match.group(2))
        near = _WRITTEN_REF.match(text, match.end())
        near_id = near.group(2).rstrip(".:-") if near is not None else ""
        try:
            work = store.by_session(written_id)
            if work is None:
                # An id no chat of this bot's has, under a label naming one of its workstreams: the bot copied
                # the link wrong (Furina's W32 link lost 16 characters from the middle of its id, 2026-11-29),
                # so it opens nothing. The ref the label names is the workstream it meant.
                # A link to another bot's chat (its profile in the query, or in the @session reference written
                # with the link's id, notifier#1164) is that bot's, never this one's W3.
                named = _LINK_REF.match(match.group(1))
                linked = _LINK_PROFILE.search(match.group(0))
                other = (
                    unquote(linked.group(1))
                    if linked is not None
                    else (near.group(1) if near is not None and near_id == written_id else None)
                )
                theirs = other is not None and other != profile
                work = store.get(named.group(1)) if named and not theirs else None
        except (sqlite3.Error, OSError):
            return None
        if work is None or not work.session_id:
            continue
        full = _link(work.ref, work.session_id, (work.executor or {}).get("bot") or profile)
        link, desktop, reference = full.partition(" @session:")
        # Only a reference to this workstream counts: another chat's stays, and this one's still goes after the link.
        # One the bot wrote with the link's own wrong id goes, replaced by the right one.
        written = near_id == work.session_id
        wrong = near is not None and near_id == written_id != work.session_id
        mended = link + (desktop + reference if desktop and not written else "")
        end = match.end()
        if wrong and desktop:
            # Written again in its place, after what the bot put between them ("— @session:…", "(@session:…").
            between = near.group(0)[: near.group(0).index("@session:")]
            mended = link + (between or " ") + "@session:" + reference
            end = near.start(2) + len(near_id)
        elif wrong:
            # No reference to put back: the wrong one goes, with the bracket the bot closed it in
            # ("(@session:bad)"), so none is left dangling (notifier#1164).
            end = near.start(2) + len(near_id)
            if "(" in near.group(0)[: near.group(0).index("@session:")] and text.startswith(
                ")", end
            ):
                end += 1
        if mended != text[match.start() : end]:
            out.append(text[last : match.start()] + mended)
            last = end
            changed = True
    return "".join(out) + text[last:] if changed else None

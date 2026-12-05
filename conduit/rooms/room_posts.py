"""Posting in rooms over Links, for Linked Rooms (designs/cross-owner-agents, N7a).

A person whose agents are in a room someone else hosts posts from their own Conduit to their own Hermes, never to
the room's home: their Hermes keeps the post, sending, and sends it to the home over the Link that invited it
(room.post). The home posts it in the room's running service as the room's user, as Conduit's own groups.send does,
with every line of it named for them ("Mona: "), so no line of theirs reads as the home's owner's in Hermes' room
prompt, and answers with the seq it got, or why it didn't (room.posted).

Both sides keep what they need in ``conduit-rooms/posts.db``, owner only: the home, which events it posted for
whom, so its pages (room_copies) and Conduit's people read (room_invites.people) say who wrote what; the person's
Hermes, what its owner sent and how it went, which Conduit lists and the framing of its agents' turns checks the
room's lines against (room_rules).

Hermes' calls come in through ``Hermes``. Nothing here imports Hermes at module level, so the tests give it a fake.
"""

from __future__ import annotations

import importlib
import logging
import re
import sqlite3
from contextlib import closing
from typing import Any, cast

from . import room_links
from .posts_store import FILE_NAME as FILE_NAME
from .posts_store import PEOPLE_POSTS as PEOPLE_POSTS
from .posts_store import SENT_TEXTS as SENT_TEXTS
from .posts_store import _db_lock, _in, _link_filter, _open, _rows
from .posts_store import by_event as by_event
from .posts_store import current_invite as current_invite
from .posts_store import forged_for as forged_for
from .posts_store import forget as forget
from .posts_store import latest as latest
from .posts_store import own_posts as own_posts
from .posts_store import path as path
from .posts_store import sent_texts as sent_texts

logger = logging.getLogger(__name__)

VERSION = 1

POST, POSTED = "room.post", "room.posted"

KINDS = (POST, POSTED)

# A post's text, before the home names its lines: well under Hermes' MAX_USER_TEXT_BYTES (64 KB) and an envelope.
MAX_TEXT_BYTES = 16_000

# The post as the home sends it, its lines named: Hermes' MAX_USER_TEXT_BYTES.
MAX_NAMED_BYTES = 64 * 1024

# Posts a person may make in one room in an hour: the home's agents answer each.
PER_HOUR = 60

HOUR_S = 3600

# A post still unanswered after this long is sent again under an id of its own when the person posts it again.
UNANSWERED_S = 600

# Who a post is from when the home's Link for its person has no name.
GUEST = "Guest"

# Why a post wasn't posted, as room.posted says it.
ERRORS = frozenset({"ended", "not_in", "too_long", "too_many", "unavailable", "bad_post"})

EVENT_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,63}")


class PostsError(Exception):
    def __init__(self, code: str, message: str, status: int = 400) -> None:
        super().__init__(message)
        self.code = code
        self.status = status


class Hermes:
    """Hermes' calls for posts: the event id Conduit's own groups.send gives a retry key
    (gateway/hosted_rooms.user_event_id)."""

    def __init__(self) -> None:
        self._call: Any = None

    def user_event_id(self, client_event_id: str) -> str:
        if self._call is None:
            try:
                self._call = getattr(
                    importlib.import_module("gateway.hosted_rooms"), "user_event_id", None
                )
            except ImportError:
                self._call = None
            if self._call is None:
                raise PostsError(
                    "unsupported", "This Hermes has no gateway.hosted_rooms.user_event_id", 501
                )
        return self._call(client_event_id)


class Posts:
    """The posts of the installation whose rooms over Links are ``rooms`` (room_invites.Rooms): its store, its
    outbox, its clock and its starter, which finds a started room's service."""

    def __init__(self, rooms: Any, *, hermes: Any = None) -> None:
        self.rooms = rooms
        self.hermes = hermes if hermes is not None else Hermes()
        self.path = path(rooms.root)
        self._told: set[str] = set()

    # --- The person's side ---------------------------------------------------------------

    def post(self, room_id: Any, event_id: Any, text: Any) -> dict[str, Any]:
        """Sends ``text`` to the room ``room_id`` someone else hosts, which this installation's agents are in:
        kept as sending until the home answers. ``event_id`` is the retry key: the same one again is the same
        post."""
        from . import room_invites

        if not isinstance(room_id, str) or not room_id:
            raise PostsError("bad_room", "Name the room")
        if not isinstance(event_id, str) or not EVENT_ID.fullmatch(event_id):
            raise PostsError(
                "bad_event_id",
                "event_id is 1 to 64 letters, digits and . _ : -, starting with a letter or digit",
            )
        text = _text(text)
        invite = _in(self.rooms.store.read()["invites"], room_id)
        if invite is None:
            raise PostsError(
                "not_in", "Your agents aren't in that room, so you can't post in it", 409
            )
        link_id, now = invite["link"], float(self.rooms.clock())
        with _db_lock, closing(_open(self.path)) as conn, conn:
            row = conn.execute(
                "SELECT text, status, created_at FROM sent WHERE link=? AND room_id=? AND event_id=?",
                (link_id, room_id, event_id),
            ).fetchone()
            if row is not None and row["text"] != text:
                raise PostsError("event_id_taken", "That event_id is another post's", 409)
            if row is None:
                conn.execute(
                    "INSERT INTO sent VALUES (?, ?, ?, ?, 'sending', NULL, NULL, ?)",
                    (link_id, room_id, event_id, text, now),
                )
            elif row["status"] == "refused":
                # Tried again: under an id of its own, since the home's Link drops one it's had.
                conn.execute(
                    "UPDATE sent SET status='sending', error=NULL WHERE link=? AND room_id=? AND "
                    "event_id=?",
                    (link_id, room_id, event_id),
                )
            sending = row is None or row["status"] != "posted"
            # Refused, or unanswered long enough that it or its answer was lost: under an id of its own too.
            again = row is not None and (
                row["status"] == "refused"
                or (row["status"] == "sending" and now - float(row["created_at"]) > UNANSWERED_S)
            )
            tried = repr(now) if again else ""
        if sending:
            with self.rooms.store.update() as state:
                room_invites._queue(
                    state,
                    link_id,
                    POST,
                    room_id,
                    {"v": VERSION, "room_id": room_id, "event_id": event_id, "text": text},
                    int(now),
                    parts=(event_id, tried) if tried else (event_id,),
                )
            self.rooms.flush()
        return self._shown(link_id, room_id, event_id)

    def listed(self, room_id: Any) -> list[dict[str, Any]]:
        """What this installation's owner posted in the room ``room_id``, oldest first, and how each went."""
        if not isinstance(room_id, str) or not room_id:
            raise PostsError("bad_room", "Name the room")
        link, params = _link_filter(self.rooms.root, room_id)
        rows = _rows(
            self.path,
            f"SELECT * FROM sent WHERE room_id=?{link} ORDER BY created_at, rowid",
            params,
        )
        return [_shown_sent(row) for row in rows]

    def sent_texts(self, room_id: str) -> list[str]:
        return sent_texts(self.rooms.root, room_id)

    def on_posted(self, received: room_links.Received) -> None:
        """The home's answer to a post: posted at a seq, or refused and why."""
        body = received.body
        if (
            not isinstance(body, dict)
            or set(body) != {"v", "room_id", "event_id", "seq", "error"}
            or body["v"] != VERSION
            or not isinstance(body["room_id"], str)
            or not isinstance(body["event_id"], str)
            or (body["error"] is None) == (body["seq"] is None)
            or (body["seq"] is not None and (type(body["seq"]) is not int or body["seq"] < 1))
            or (body["error"] is not None and body["error"] not in ERRORS)
        ):
            logger.info(
                "Linked Rooms dropped a room.posted from Link %s that isn't one", received.link_id
            )
            return
        status = "posted" if body["error"] is None else "refused"
        changed = 0
        if self.path.exists():
            with _db_lock, closing(_open(self.path)) as conn, conn:
                # A post the home posted stays posted, whatever an older answer to an earlier try says.
                changed = conn.execute(
                    "UPDATE sent SET status=?, seq=?, error=? WHERE link=? AND room_id=? "
                    "AND event_id=? AND (?='posted' OR status!='posted')",
                    (
                        status,
                        body["seq"],
                        body["error"],
                        received.link_id,
                        body["room_id"],
                        body["event_id"],
                        status,
                    ),
                ).rowcount
                changed = (
                    changed
                    or conn.execute(
                        "SELECT 1 FROM sent WHERE link=? AND room_id=? AND event_id=?",
                        (received.link_id, body["room_id"], body["event_id"]),
                    ).fetchone()
                    is not None
                )
        if not changed:
            logger.info(
                "Linked Rooms dropped a room.posted from Link %s for a post it didn't send",
                received.link_id,
            )

    def _shown(self, link_id: str, room_id: str, event_id: str) -> dict[str, Any]:
        [row] = _rows(
            self.path,
            "SELECT * FROM sent WHERE link=? AND room_id=? AND event_id=?",
            (link_id, room_id, event_id),
        )
        return _shown_sent(row)

    # --- The home's side ----------------------------------------------------------------

    def on_post(self, received: room_links.Received) -> None:
        """A person's post in a room this installation hosts: posted in the room, named for them, if they have an
        agent in it; answered either way."""
        from . import room_invites

        body = received.body
        if (
            not isinstance(body, dict)
            or set(body) != {"v", "room_id", "event_id", "text"}
            or body["v"] != VERSION
            or not isinstance(body["room_id"], str)
            or not isinstance(body["event_id"], str)
            or not EVENT_ID.fullmatch(body["event_id"])
        ):
            logger.info(
                "Linked Rooms dropped a room.post from Link %s that isn't one", received.link_id
            )
            return
        room_id, link_id, client_id = body["room_id"], received.link_id, body["event_id"]
        draft = self.rooms.store.read()["drafts"].get(room_id)
        seq, error = None, None
        try:
            # Posted already, its answer lost: where it is, though they've left or the room has ended since.
            posted = (
                _rows(
                    self.path,
                    "SELECT seq FROM posted WHERE room_id=? AND link=? AND client_id=? AND seq>0",
                    (room_id, link_id, client_id),
                )
                if draft is not None
                else []
            )
        except (sqlite3.Error, OSError):
            posted = []
        if posted:
            seq = int(posted[0]["seq"])
        elif draft is None or not (
            any(member["link"] == link_id for member in draft.get("members") or ())
            or (draft["links"].get(link_id) or {}).get("just_me")
        ):
            error = "not_in"
        elif draft["status"] != "started":
            error = "ended"
        elif (
            not any(
                member["link"] == link_id and member.get("status", "in") == "in"
                for member in draft["members"]
            )
            and (draft["links"].get(link_id) or {}).get("just_me") is not True
        ):
            error = "not_in"
        else:
            try:
                text = _text(body["text"])
            except PostsError as exc:
                error = exc.code if exc.code in ERRORS else "bad_post"
        if error is None and seq is None:
            try:
                post_key = f"post:{room_invites.peer_id(link_id)}:{client_id}"
                event_id = self.hermes.user_event_id(post_key)
            except Exception as exc:
                self._tell_once(
                    "event_id",
                    "Linked Rooms can't take posts in its rooms: %s",
                    exc if isinstance(exc, PostsError) else type(exc).__name__,
                )
                event_id, error = None, "unavailable"
        if error is None and seq is None:
            try:
                seq = self._posted_seq(room_id, cast(str, event_id))
                recent = self._recent(room_id, link_id) if seq is None else 0
            except (sqlite3.Error, OSError) as exc:
                logger.info(
                    "Linked Rooms couldn't read the posts of room %s (%s)",
                    room_id,
                    type(exc).__name__,
                )
                error = "unavailable"
        if error is None:
            if seq is None and recent >= PER_HOUR:
                error = "too_many"
            elif seq is None:
                named = _named(text, poster(draft["links"][link_id].get("name")))
                if len(named.encode("utf-8")) > MAX_NAMED_BYTES:
                    error = "too_long"
            if error is None and seq is None:
                # Kept before it's sent, with no seq yet: a page the rooms loop reads meanwhile says who it's by.
                try:
                    with _db_lock, closing(_open(self.path)) as conn, conn:
                        conn.execute(
                            "INSERT OR IGNORE INTO posted VALUES (?, ?, 0, ?, ?, ?)",
                            (room_id, event_id, link_id, client_id, float(self.rooms.clock())),
                        )
                except (sqlite3.Error, OSError) as exc:
                    logger.warning(
                        "Linked Rooms couldn't keep a post in room %s (%s)",
                        room_id,
                        type(exc).__name__,
                    )
                    error = "unavailable"
            if error is None and seq is None:
                try:
                    found = self.rooms.starter.find(draft.get("started_in") or draft["where"])
                    # A thread of its own, named as its id is, as Conduit's and Desktop's messages are: Hermes
                    # routes only a message that opens a thread (Who answers, Hermes 0.23).
                    event = found.service.send(
                        room_id=room_id,
                        event_id=event_id,
                        payload={"thread_id": post_key, "text": named},
                    )
                    seq = int(event["seq"])
                except Exception as exc:
                    logger.info(
                        "Linked Rooms couldn't post in room %s for Link %s (%s)",
                        room_id,
                        link_id,
                        getattr(exc, "code", type(exc).__name__),
                    )
                    error = "unavailable"
                # A send that failed may still have posted it: who it's for stays, its seq waits for a resend.
                if error is None:
                    try:
                        with _db_lock, closing(_open(self.path)) as conn, conn:
                            conn.execute(
                                "UPDATE posted SET seq=? WHERE room_id=? AND event_id=?",
                                (seq, room_id, event_id),
                            )
                    except (sqlite3.Error, OSError) as exc:
                        # Posted, and who it's for is kept: a resend is the same event and fills in its seq.
                        logger.warning(
                            "Linked Rooms couldn't keep a post's seq in room %s (%s)",
                            room_id,
                            type(exc).__name__,
                        )
        answer = {
            "v": VERSION,
            "room_id": room_id,
            "event_id": client_id,
            "seq": seq if error is None else None,
            "error": error,
        }
        with self.rooms.store.update() as state:
            room_invites._queue(
                state,
                link_id,
                POSTED,
                room_id,
                answer,
                int(self.rooms.clock()),
                parts=(client_id, error or "", received.message_id),
            )
        self.rooms.flush()

    def _posted_seq(self, room_id: str, event_id: str) -> int | None:
        rows = _rows(
            self.path, "SELECT seq FROM posted WHERE room_id=? AND event_id=?", (room_id, event_id)
        )
        return int(rows[0]["seq"]) if rows and rows[0]["seq"] else None

    def _recent(self, room_id: str, link_id: str) -> int:
        rows = _rows(
            self.path,
            "SELECT COUNT(*) AS n FROM posted WHERE room_id=? AND link=? AND posted_at>?",
            (room_id, link_id, float(self.rooms.clock()) - HOUR_S),
        )
        return int(rows[0]["n"]) if rows else 0

    def _tell_once(self, key: str, message: str, *args: Any) -> None:
        if key not in self._told:
            self._told.add(key)
            logger.info(message, *args)


def _text(value: Any) -> str:
    if not isinstance(value, str):
        raise PostsError("bad_text", "text is the post's words")
    # Every kind of line break is one, so no line goes without its name (_named).
    text = "\n".join(value.splitlines()).strip()
    if not text:
        raise PostsError("empty", "Write something to post")
    if len(text.encode("utf-8")) > MAX_TEXT_BYTES:
        raise PostsError("too_long", f"A post is at most {MAX_TEXT_BYTES} bytes")
    return text


# A name a post goes under: letters, digits, spaces and a little punctuation, never a colon, a bracket or a quote,
# so no named line reads like another part of Hermes' room prompt ("User (user): ", "@handle: ").
_POSTER = re.compile(r"[^\W_][\w .'\u2019&-]{0,63}")


def poster(name: Any) -> str:
    """The name a Link's posts go under: its name when it's a plain one, else GUEST."""
    return name if isinstance(name, str) and _POSTER.fullmatch(name) else GUEST


def _named(text: str, name: str) -> str:
    return "\n".join(f"{name}: {line}" for line in text.split("\n"))


def _shown_sent(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "event_id": row["event_id"],
        "text": row["text"],
        "status": row["status"],
        "seq": None if row["seq"] is None else int(row["seq"]),
        "error": row["error"],
        "created_at": float(row["created_at"]),
    }

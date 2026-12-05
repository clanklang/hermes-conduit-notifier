"""Parse link invitations, capabilities and mailbox addresses."""

from __future__ import annotations

import ipaddress
import json
import re
import secrets
import urllib.parse
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ... import sealing  # ty: ignore[import-not-found]
from . import room_envelope, room_identity, room_mailbox
from .link_state import VERSION, LinkError, _public_key


def _link_error(exc: Exception) -> LinkError:
    if isinstance(exc, LinkError):
        return exc
    if isinstance(exc, room_mailbox.MailboxError):
        return LinkError(exc.code, str(exc), 503 if exc.retryable else 502)
    if isinstance(exc, room_envelope.EnvelopeError):
        return LinkError(exc.code, str(exc), exc.status)
    if isinstance(exc, room_identity.IdentityError):
        return LinkError(exc.code, str(exc), 503)
    if isinstance(exc, OSError):
        # The send lock, which a long pass held past the wait for it, or the
        # store; its text can name this host's paths.
        return LinkError(
            "busy", "This Hermes was busy with the rooms mailbox; try again in a minute", 503
        )
    raise exc


URL_PREFIX = "conduit://link/"

INVITE_TTL_S = 24 * 3600

# Past this, with a day's slack for its maker's clock, an invite can't be one
# this plugin made.
LONGEST_INVITE_S = 2 * INVITE_TTL_S

NAME_MAX = 64

_PLUGIN = re.compile(r"^\d{1,6}(?:\.\d{1,6}){1,3}\Z")

MAX_HELLO_KINDS = 128

_ID = re.compile(r"^[A-Za-z0-9_-]{1,48}\Z")

_INVITE_FIELDS = frozenset({"v", "name", "sign", "seal", "mailbox", "invite", "token", "exp"})

_ACCEPT_FIELDS = frozenset({"sign", "seal", "name", "mailbox", "token", "invite", "invite_token"})


@dataclass(frozen=True)
class Invite:
    """What an invite URL holds."""

    name: str
    sign: bytes
    seal: bytes
    mailbox: str
    id: str
    token: str = field(repr=False)
    expires_at: int


@dataclass(frozen=True)
class Received:
    """An envelope from a linked installation, for its kind's handler:
    ``root`` is the installation it came to, and ``age`` how long it waited
    at the mailbox by the mailbox's clock (None when the read had no Date)."""

    link_id: str
    kind: str
    message_id: str
    at: int
    body: dict
    age: int | None = None
    root: Path | None = None


def parse_invite(url: Any, now: int | None = None) -> Invite:
    """The invite in a ``conduit://link/`` URL. Raises LinkError("bad_invite")
    for anything else, and, given ``now``, for one that says it lasts longer
    than invites do."""
    refused = LinkError("bad_invite", "That isn't a Conduit link invite")
    if not isinstance(url, str):
        raise refused
    url = url.strip()
    if len(url) > 2048 or not url.startswith(URL_PREFIX):
        raise refused
    try:
        fields = json.loads(sealing.unb64u(url[len(URL_PREFIX) :], LinkError))
    except (LinkError, ValueError, RecursionError):  # bytes that aren't UTF-8 included
        raise refused from None
    if (
        not isinstance(fields, dict)
        or set(fields) != _INVITE_FIELDS
        or type(fields["v"]) is not int
        or fields["v"] != VERSION
    ):
        raise refused
    name, sign, seal = (
        _checked_name(fields["name"]),
        _public_key(fields["sign"]),
        _public_key(fields["seal"]),
    )
    mailbox = _canonical_mailbox(fields["mailbox"])
    invite_id, token, expires_at = fields["invite"], fields["token"], fields["exp"]
    if (
        name is None
        or sign is None
        or seal is None
        or mailbox is None
        or not _is_id(invite_id)
        or not _is_token(token)
        or not _whole(expires_at)
    ):
        raise refused
    if now is not None and expires_at > now + LONGEST_INVITE_S:
        raise LinkError(
            "bad_invite",
            "That invite says it lasts longer than invites do; the clock where it was "
            "made may be wrong",
        )
    return Invite(
        name=name,
        sign=sign,
        seal=seal,
        mailbox=mailbox,
        id=invite_id,
        token=token,
        expires_at=expires_at,
    )


def _peer_from(body: Any) -> dict[str, Any] | None:
    """What a link.hello says, or None for one that isn't."""
    if (
        not isinstance(body, dict)
        or set(body) != {"v", "plugin", "kinds"}
        or type(body["v"]) is not int
    ):
        return None
    plugin, kinds = body["plugin"], body["kinds"]
    if (
        not isinstance(plugin, str)
        or not _PLUGIN.match(plugin)
        or not isinstance(kinds, list)
        or len(kinds) > MAX_HELLO_KINDS
        or not all(isinstance(kind, str) and room_envelope.KIND.match(kind) for kind in kinds)
    ):
        return None
    return {"plugin": plugin, "kinds": sorted(set(kinds))}


def _own_from(body: Any) -> dict[str, Any] | None:
    """What a link.own says, or None for one that isn't."""
    if (
        not isinstance(body, dict)
        or set(body) != {"v", "own", "seq"}
        or type(body["v"]) is not int
        or type(body["own"]) is not bool
        or type(body["seq"]) is not int
        or body["seq"] < 1
    ):
        return None
    return {"own": body["own"], "seq": body["seq"]}


def _words(sign: bytes, seal: bytes) -> list[str]:
    try:
        return list(room_identity.fingerprint_words(sign, seal))
    except room_identity.IdentityError as exc:  # the plugin's word list is missing or changed
        raise _link_error(exc) from None


def _accept_fields(body: dict) -> dict[str, Any] | None:
    if set(body) != _ACCEPT_FIELDS:
        return None
    name, sign, seal = (
        _checked_name(body["name"]),
        _public_key(body["sign"]),
        _public_key(body["seal"]),
    )
    if (
        name is None
        or sign is None
        or seal is None
        or not _is_token(body["token"])
        or not _is_id(body["invite"])
        or not _is_token(body["invite_token"])
        or not isinstance(body["mailbox"], str)
    ):
        return None
    return {
        "name": name,
        "sign": sign,
        "seal": seal,
        "token": body["token"],
        "invite": body["invite"],
        "invite_token": body["invite_token"],
        "mailbox": body["mailbox"],
    }


def _canonical_mailbox(value: Any) -> str | None:
    try:
        url = room_mailbox.base_url(value)
    except room_mailbox.MailboxError:
        return None
    return url if url == value else None


def _peer_mailbox(value: Any, mine: str) -> str | None:
    """The other side's mailbox URL, when this Hermes may call it, so nobody
    can point it at a service of this computer's or its network's: http
    (only ever on this host) while this Hermes' own is too (tests, a mailbox
    beside Hermes), and one on this computer or a private network only when
    it's this Hermes' own."""
    url = _canonical_mailbox(value)
    if url is None:
        return None
    if url.startswith("http://"):
        return url if mine.startswith("http://") else None
    return None if url != mine and _private_host(url) else url


def _private_host(url: str) -> bool:
    """Whether a mailbox URL's host is this computer or on a private network:
    a name only when it's localhost, since what other names resolve to isn't
    known until they're called."""
    host = urllib.parse.urlsplit(url).hostname or ""
    if host == "localhost" or host.endswith(".localhost"):
        return True
    try:
        return not ipaddress.ip_address(host).is_global
    except ValueError:
        return False


def _key_of(entry: dict[str, Any], name: str) -> bytes:
    return sealing.unb64u(entry[name], LinkError)


def _checked_name(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    name = value.strip()
    return name if 1 <= len(name) <= NAME_MAX and name.isprintable() else None


def _name(value: Any) -> str:
    name = _checked_name(value)
    if name is None:
        raise LinkError("bad_name", f"A name is 1 to {NAME_MAX} characters, on one line")
    return name


def _is_id(value: Any) -> bool:
    return isinstance(value, str) and bool(_ID.match(value))


def _is_token(value: Any) -> bool:
    return isinstance(value, str) and bool(room_mailbox.SEND_TOKEN.match(value))


def _whole(value: Any) -> bool:
    return type(value) is int and value >= 0


def _new_id(size: int) -> str:
    return sealing.b64u(secrets.token_bytes(size))


def _invite_sender(invite_id: str) -> str:
    return f"i-{invite_id}"


def _link_sender(link_id: str) -> str:
    return f"l-{link_id}"
